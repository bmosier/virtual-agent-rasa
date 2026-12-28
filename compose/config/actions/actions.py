"""Custom actions -- the assistant's only connection to the real lab.

THE RULE THIS FILE EXISTS TO ENFORCE: everything here reads, except
ActionSubmitRestartRequest, and that one publishes a request to the event spine
rather than acting. The assistant has no path to mutate a guest, by
construction, not by policy.

That mirrors ServiceNow -- Virtual Agent opens the request, a workflow with its
own approvals executes it -- and it lands inside the boundary the functions
tier already drew, instead of arguing with it (functions/README.md, "What the
default pool may do": Read. That is the whole list.)

DEPENDENCIES: rasa-sdk and the standard library. Nothing else.

That is a deliberate constraint, not an aesthetic one. It means the stock
rasa/rasa-sdk image runs this unmodified, so there is no image to build in
images/, no CI job to wait on, and no third version of "what is actually
running". The cost is urllib instead of a nicer HTTP client, which for five
read-only calls is not a cost.

The constraint breaks the moment an action needs to read LAB_EVENTS (nats-py)
or the Hatchet run history (psycopg2). That is the point at which a custom
image earns its place -- see README.md, "Where this goes next".
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from rasa_sdk import Action, FormValidationAction, Tracker
from rasa_sdk.events import EventType, SlotSet
from rasa_sdk.executor import CollectingDispatcher
from rasa_sdk.types import DomainDict

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = float(os.environ.get("LAB_HTTP_TIMEOUT", "8"))

HOST_NAME = os.environ.get("LAB_HOST_NAME", "hypervisor-01")
LAB_DOMAIN = os.environ.get("LAB_DOMAIN", "example.internal")

GATUS_URL = os.environ.get("GATUS_URL", "http://gatus:8080")

PVE_URL = os.environ.get("PVE_URL", "https://hypervisor:8006")
PVE_TOKEN_ID = os.environ.get("PVE_TOKEN_ID", "")
PVE_TOKEN_SECRET = os.environ.get("PVE_TOKEN_SECRET", "")

GLANCES_URL = os.environ.get("GLANCES_URL", "http://glances:61208")
GLANCES_USER = os.environ.get("GLANCES_USER", "")
GLANCES_PASSWORD = os.environ.get("GLANCES_PASSWORD", "")

INGRESS_URL = os.environ.get("INGRESS_URL", "http://event-ingress:8090")
INGRESS_TOKEN = os.environ.get("INGRESS_TOKEN", "")

# Optional comma-separated list of service check names expected to be red
# (e.g. intentionally powered-off or retired services).
EXPECTED_DOWN_SERVICES: set[str] = {
    s.strip().lower()
    for s in os.environ.get("EXPECTED_DOWN_SERVICES", "").split(",")
    if s.strip()
}

# Optional mount point substring to flag separately as unbacked-up / critical.
CRITICAL_MOUNT = os.environ.get("CRITICAL_MOUNT", "")

# Hypervisor serves a self-signed certificate by default. Verification is
# disabled strictly for the hypervisor host context, never globally.
_PVE_SSL_CTX = ssl._create_unverified_context()

# Service directory lookup (configurable domain via LAB_DOMAIN).
SERVICE_URLS: dict[str, str] = {
    "hypervisor": f"https://hypervisor.{LAB_DOMAIN}",
    "dns": f"https://dns.{LAB_DOMAIN}",
    "git": f"https://git.{LAB_DOMAIN}",
    "registry": f"https://registry.{LAB_DOMAIN}",
    "postgres": f"https://postgres.{LAB_DOMAIN}",
    "backup": f"https://backup.{LAB_DOMAIN}",
    "dash": f"https://dash.{LAB_DOMAIN}",
    "status": f"https://status.{LAB_DOMAIN}",
    "metrics": f"https://metrics.{LAB_DOMAIN}",
    "vault": f"https://vault.{LAB_DOMAIN}",
    "keycloak": f"https://keycloak.{LAB_DOMAIN}",
    "events": f"https://events.{LAB_DOMAIN}",
    "workflows": f"https://workflows.{LAB_DOMAIN}",
    "hook": f"https://hook.{LAB_DOMAIN}",
    "files": f"smb://files.{LAB_DOMAIN}",
}


def _fetch_sync(
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> Any:
    """Blocking JSON fetch. Always called through _fetch, never directly."""
    request = urllib.request.Request(url, data=body, headers=headers or {})
    if body is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(
        request, timeout=HTTP_TIMEOUT, context=ssl_context
    ) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


async def _fetch(
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> Any:
    """Run a blocking fetch off the event loop.

    run_in_executor rather than asyncio.to_thread: to_thread landed in 3.9 and
    rasa-sdk 3.6 still supports 3.8. This works on both.
    """
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None, lambda: _fetch_sync(url, headers, body, ssl_context)
    )


def _basic_auth(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _pve_headers() -> dict[str, str]:
    return {"Authorization": f"PVEAPIToken={PVE_TOKEN_ID}={PVE_TOKEN_SECRET}"}


def _unavailable(dispatcher: CollectingDispatcher, what: str, err: Exception) -> None:
    """Report a failed read as a failed read.

    Naming the source is the whole point. "I couldn't reach Gatus" and "nothing
    is wrong" are different answers, and an assistant that blurs them is worse
    than no assistant -- the same reason fn/dns_health names which of the four
    DNS layers broke instead of saying "DNS is down".
    """
    logger.warning("read failed: %s: %s", what, err)
    dispatcher.utter_message(
        text=f"I couldn't reach {what} ({type(err).__name__}), so I don't know. "
        f"That's a failure to read, not a clean bill of health."
    )


class ActionLabHealth(Action):
    """Overall health, from the configured Gatus endpoint."""

    def name(self) -> str:
        return "action_lab_health"

    async def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> list[EventType]:
        try:
            endpoints = await _fetch(f"{GATUS_URL}/api/v1/endpoints/statuses")
        except Exception as err:
            _unavailable(dispatcher, "Gatus", err)
            return []

        failing, healthy, unknown = [], 0, []
        for endpoint in endpoints or []:
            name = endpoint.get("name") or endpoint.get("key") or "?"
            results = endpoint.get("results") or []
            if not results:
                unknown.append(name)
                continue
            if results[-1].get("success"):
                healthy += 1
            else:
                failing.append(name)

        total = healthy + len(failing) + len(unknown)
        if not failing and not unknown:
            dispatcher.utter_message(text=f"All {total} checks are green.")
            return []

        lines = [f"{healthy}/{total} checks green."]
        if failing:
            lines.append("")
            lines.append("Failing: " + ", ".join(sorted(failing)))
            # Only claim a red is deliberate when that red is actually present
            # and listed in EXPECTED_DOWN_SERVICES.
            deliberate = sorted(
                n for n in failing if n.lower() in EXPECTED_DOWN_SERVICES
            )
            if deliberate:
                lines.append("")
                lines.append(
                    "Possibly deliberate: " + ", ".join(deliberate)
                    + " — listed in EXPECTED_DOWN_SERVICES (retired or"
                    " intentionally stopped). Verify against your registry."
                )
        if unknown:
            lines.append("Not yet reported: " + ", ".join(sorted(unknown)))

        dispatcher.utter_message(text="\n".join(lines))
        return []


class ActionGuestStatus(Action):
    """One guest's live state, from the Proxmox API with a read-only token."""

    def name(self) -> str:
        return "action_guest_status"

    async def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> list[EventType]:
        wanted = (tracker.get_slot("guest") or "").strip().lower()
        if not wanted:
            dispatcher.utter_message(
                text="Which guest? Give me a name or a container id."
            )
            return []

        if not PVE_TOKEN_ID or not PVE_TOKEN_SECRET:
            dispatcher.utter_message(
                text="No Proxmox token is configured, so I can't read guest state. "
                "See lab/rasa/README.md -- the token is functions@pve!va."
            )
            return []

        try:
            payload = await _fetch(
                f"{PVE_URL}/api2/json/cluster/resources?type=vm",
                headers=_pve_headers(),
                ssl_context=_PVE_SSL_CTX,
            )
        except Exception as err:
            _unavailable(dispatcher, "the Proxmox API", err)
            return []

        resources = (payload or {}).get("data") or []
        match = None
        for resource in resources:
            name = str(resource.get("name") or "").lower()
            vmid = str(resource.get("vmid") or "")
            if wanted in (name, vmid):
                match = resource
                break

        if match is None:
            known = sorted(
                str(r.get("name")) for r in resources if r.get("name")
            )
            dispatcher.utter_message(
                text=f"I don't see a guest called '{wanted}'.\n\n"
                f"Proxmox knows: {', '.join(known)}"
            )
            return []

        status = match.get("status", "?")
        kind = match.get("type", "?")
        vmid = match.get("vmid", "?")
        lines = [f"{match.get('name')} ({kind} {vmid}) is {status}."]

        if status == "running":
            uptime = int(match.get("uptime") or 0)
            days, rem = divmod(uptime, 86400)
            hours, rem = divmod(rem, 3600)
            minutes = rem // 60
            uptime_str = (
                f"{days}d {hours}h" if days else f"{hours}h {minutes}m"
            )

            mem, maxmem = match.get("mem") or 0, match.get("maxmem") or 0
            disk, maxdisk = match.get("disk") or 0, match.get("maxdisk") or 0
            cpu, maxcpu = match.get("cpu") or 0, match.get("maxcpu") or 0

            lines.append(f"Up {uptime_str}.")
            if maxmem:
                lines.append(
                    f"Memory {mem / 2**30:.1f} / {maxmem / 2**30:.1f} GiB "
                    f"({100 * mem / maxmem:.0f}%)"
                )
            lines.append(f"CPU {100 * float(cpu):.1f}% of {maxcpu} cores")
            # maxdisk is 0 for a guest whose root is a bind mount, and a 0%
            # figure would read as "empty" rather than "not measurable here".
            if maxdisk:
                lines.append(
                    f"Disk {disk / 2**30:.1f} / {maxdisk / 2**30:.1f} GiB "
                    f"({100 * disk / maxdisk:.0f}%)"
                )

        dispatcher.utter_message(text="\n".join(lines))
        return []


class ActionStorage(Action):
    """Host CPU, memory, temperature and per-volume usage, from glances."""

    def name(self) -> str:
        return "action_storage"

    async def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> list[EventType]:
        if not GLANCES_USER or not GLANCES_PASSWORD:
            dispatcher.utter_message(
                text="No glances credential is configured, so I can't read the host."
            )
            return []

        headers = _basic_auth(GLANCES_USER, GLANCES_PASSWORD)
        try:
            filesystems = await _fetch(f"{GLANCES_URL}/api/4/fs", headers=headers)
            quicklook = await _fetch(
                f"{GLANCES_URL}/api/4/quicklook", headers=headers
            )
        except Exception as err:
            _unavailable(dispatcher, f"glances on {HOST_NAME}", err)
            return []

        lines = [f"{HOST_NAME}:"]
        if quicklook:
            cpu = quicklook.get("cpu")
            mem = quicklook.get("mem")
            if cpu is not None:
                lines.append(f"CPU {cpu:.0f}%   Memory {mem:.0f}%")

        for filesystem in filesystems or []:
            mount = filesystem.get("mnt_point", "?")
            size = filesystem.get("size") or 0
            used = filesystem.get("used") or 0
            if not size:
                continue
            percent = 100 * used / size
            # Call out a configured critical/unbacked-up mount separately from
            # standard threshold alerts.
            flag = ""
            if CRITICAL_MOUNT and CRITICAL_MOUNT in mount:
                flag = "  <- critical mount (no redundancy)"
            elif percent >= 90:
                flag = "  <- nearly full"
            lines.append(
                f"{mount}  {used / 2**40:.2f} / {size / 2**40:.2f} TiB "
                f"({percent:.0f}%){flag}"
            )

        dispatcher.utter_message(text="\n".join(lines))
        return []


class ActionServiceUrl(Action):
    """Where a service lives. A knowledge lookup -- no network call."""

    def name(self) -> str:
        return "action_service_url"

    async def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> list[EventType]:
        wanted = (tracker.get_slot("service") or "").strip().lower()
        if not wanted:
            dispatcher.utter_message(text="Which service?")
            return []

        url = SERVICE_URLS.get(wanted)
        if url:
            dispatcher.utter_message(text=f"{wanted}: {url}")
        else:
            dispatcher.utter_message(
                text=f"I don't have a route for '{wanted}'.\n\n"
                f"I know: {', '.join(sorted(SERVICE_URLS))}"
            )
        # Clear it so the next lookup cannot silently answer about the last one.
        return [SlotSet("service", None)]


class ValidateGuestRestartForm(FormValidationAction):
    """Check the guest exists before the form will accept it.

    Doing this in validation rather than at submit is what makes the assistant
    say "there is no guest called that" while it can still be corrected, rather
    than filing a request against a name nothing will match.
    """

    def name(self) -> str:
        return "validate_guest_restart_form"

    async def validate_guest(
        self,
        slot_value: Any,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> dict[str, Any]:
        wanted = str(slot_value or "").strip().lower()
        if not wanted:
            return {"guest": None}

        if not PVE_TOKEN_ID or not PVE_TOKEN_SECRET:
            # No token means no way to check. Accept the name and let whoever
            # reads the request sort it out -- refusing here would make the
            # topic unusable for a configuration problem it did not cause.
            return {"guest": wanted}

        try:
            payload = await _fetch(
                f"{PVE_URL}/api2/json/cluster/resources?type=vm",
                headers=_pve_headers(),
                ssl_context=_PVE_SSL_CTX,
            )
        except Exception as err:
            logger.warning("guest validation could not reach PVE: %s", err)
            return {"guest": wanted}

        for resource in (payload or {}).get("data") or []:
            if wanted in (
                str(resource.get("name") or "").lower(),
                str(resource.get("vmid") or ""),
            ):
                # Normalise an id to the name so the request record is readable.
                return {"guest": str(resource.get("name") or wanted)}

        dispatcher.utter_message(
            text=f"There's no guest called '{wanted}'. Try again?"
        )
        return {"guest": None}


class ActionSubmitRestartRequest(Action):
    """File a restart request on the event spine. DOES NOT RESTART ANYTHING.

    Publishes lab.va.request.submitted to the configured event ingress. Nothing
    consumes that subject yet, and that is a safe state rather than a broken
    one: bridge.py stores an unmapped subject and triggers nothing, so the
    record exists in LAB_EVENTS from the first request and a consumer can be
    added later without losing the history (functions/README.md, "Subjects in,
    event keys out").
    """

    def name(self) -> str:
        return "action_submit_restart_request"

    async def run(
        self,
        dispatcher: CollectingDispatcher,
        tracker: Tracker,
        domain: DomainDict,
    ) -> list[EventType]:
        guest = tracker.get_slot("guest")
        reason = tracker.get_slot("reason")

        # A FLAT object, not a {ts, source, data} envelope.
        #
        # The ingress builds the envelope itself: it passes the whole POST body
        # through as `data` and lifts a top-level `source` out of it for the
        # envelope (functions/ingress.py `_generic`, defaulting to "ingress").
        # Posting a pre-built envelope produces a visibly nested one --
        # {"ts":..,"source":..,"data":{"ts":..,"source":..,"data":{...}}} -- which
        # is what the first version of this did. Match the Proxmox hookscript,
        # which is the canonical /publish/<subject> client and posts flat.
        #
        # No `ts` either: labfn.publish stamps it at the spine, and a timestamp
        # from this container would be a second, slightly different one.
        payload = {
            "source": "rasa-va",
            "guest": guest,
            "reason": reason,
            "conversation_id": tracker.sender_id,
            "requested_action": "restart",
        }

        clear = [SlotSet("guest", None), SlotSet("reason", None)]

        if not INGRESS_TOKEN:
            dispatcher.utter_message(
                text="I have no ingress token, so I can't file that. "
                "Nothing was recorded."
            )
            return clear

        try:
            await _fetch(
                f"{INGRESS_URL}/publish/lab.va.request.submitted",
                headers={"Authorization": f"Bearer {INGRESS_TOKEN}"},
                body=json.dumps(payload).encode(),
            )
        except Exception as err:
            _unavailable(dispatcher, "the event ingress", err)
            return clear

        dispatcher.utter_message(
            text=f"Filed a restart request for {guest}.\n\n"
            f"Reason: {reason}\n\n"
            f"To be clear about what that did: it published a request to the "
            f"event spine. Nothing has restarted and nothing will until a "
            f"human or approval workflow acts on it."
        )
        return clear
