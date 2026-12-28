"""Unit tests for the Rasa Virtual Agent custom actions (zero external services required)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


def _install_rasa_sdk_stubs() -> None:
    """Provide minimal rasa_sdk base classes so actions.py imports cleanly without rasa-sdk."""
    if "rasa_sdk" in sys.modules:
        return

    rasa_sdk = types.ModuleType("rasa_sdk")
    events = types.ModuleType("rasa_sdk.events")
    executor = types.ModuleType("rasa_sdk.executor")
    sdk_types = types.ModuleType("rasa_sdk.types")

    class Action:
        def name(self) -> str:
            raise NotImplementedError

    class FormValidationAction(Action):
        pass

    class Tracker:
        def __init__(self, slots: dict[str, object] | None = None, sender_id: str = "u-1") -> None:
            self._slots = slots or {}
            self.sender_id = sender_id

        def get_slot(self, key: str) -> object:
            return self._slots.get(key)

    class CollectingDispatcher:
        def __init__(self) -> None:
            self.messages: list[str] = []

        def utter_message(self, text: str = "", **_: object) -> None:
            self.messages.append(text)

    def SlotSet(key: str, value: object) -> dict[str, object]:
        return {"event": "slot", "name": key, "value": value}

    rasa_sdk.Action = Action  # type: ignore[attr-defined]
    rasa_sdk.FormValidationAction = FormValidationAction  # type: ignore[attr-defined]
    rasa_sdk.Tracker = Tracker  # type: ignore[attr-defined]
    events.EventType = dict  # type: ignore[attr-defined]
    events.SlotSet = SlotSet  # type: ignore[attr-defined]
    executor.CollectingDispatcher = CollectingDispatcher  # type: ignore[attr-defined]
    sdk_types.DomainDict = dict  # type: ignore[attr-defined]

    sys.modules["rasa_sdk"] = rasa_sdk
    sys.modules["rasa_sdk.events"] = events
    sys.modules["rasa_sdk.executor"] = executor
    sys.modules["rasa_sdk.types"] = sdk_types


def _load_actions_module():
    _install_rasa_sdk_stubs()
    path = (
        Path(__file__).resolve().parents[1] / "compose" / "config" / "actions" / "actions.py"
    )
    spec = importlib.util.spec_from_file_location("va_actions", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


actions_mod = _load_actions_module()


class TestVirtualAgentActions(unittest.TestCase):
    def _dispatcher(self):
        return sys.modules["rasa_sdk.executor"].CollectingDispatcher()

    def _tracker(self, slots=None, sender_id="sess-1"):
        return sys.modules["rasa_sdk"].Tracker(slots=slots, sender_id=sender_id)

    def test_lab_health_reports_green_and_honest_failure(self) -> None:
        action = actions_mod.ActionLabHealth()
        disp = self._dispatcher()
        with patch.object(
            actions_mod,
            "_fetch",
            new=AsyncMock(
                return_value=[
                    {"name": "postgres", "results": [{"success": True}]},
                    {"name": "keycloak", "results": [{"success": True}]},
                ]
            ),
        ):
            asyncio.run(action.run(disp, self._tracker(), {}))
        self.assertEqual(disp.messages[-1], "All 2 checks are green.")

        # Failed read must NEVER report healthy.
        disp_err = self._dispatcher()
        with patch.object(
            actions_mod, "_fetch", new=AsyncMock(side_effect=TimeoutError("timed out"))
        ):
            asyncio.run(action.run(disp_err, self._tracker(), {}))
        self.assertIn("failure to read, not a clean bill of health", disp_err.messages[-1])

    def test_service_url_lookup_and_slot_clearing(self) -> None:
        action = actions_mod.ActionServiceUrl()
        disp = self._dispatcher()
        events = asyncio.run(action.run(disp, self._tracker({"service": "keycloak"}), {}))
        self.assertIn("keycloak: https://keycloak.", disp.messages[-1])
        self.assertEqual(events, [{"event": "slot", "name": "service", "value": None}])

    def test_guest_status_normalizes_and_formats_metrics(self) -> None:
        action = actions_mod.ActionGuestStatus()
        disp = self._dispatcher()
        mock_pve = {
            "data": [
                {
                    "name": "postgresql",
                    "type": "lxc",
                    "vmid": 201,
                    "status": "running",
                    "uptime": 90000,
                    "mem": 2 * 2**30,
                    "maxmem": 4 * 2**30,
                    "cpu": 0.12,
                    "maxcpu": 4,
                    "disk": 10 * 2**30,
                    "maxdisk": 100 * 2**30,
                }
            ]
        }
        with (
            patch.object(actions_mod, "PVE_TOKEN_ID", "tok"),
            patch.object(actions_mod, "PVE_TOKEN_SECRET", "sec"),
            patch.object(actions_mod, "_fetch", new=AsyncMock(return_value=mock_pve)),
        ):
            asyncio.run(action.run(disp, self._tracker({"guest": "201"}), {}))
        self.assertIn("postgresql (lxc 201) is running.", disp.messages[-1])
        self.assertIn("Memory 2.0 / 4.0 GiB (50%)", disp.messages[-1])

    def test_submit_restart_publishes_flat_event_and_clears_slots(self) -> None:
        action = actions_mod.ActionSubmitRestartRequest()
        disp = self._dispatcher()
        mock_fetch = AsyncMock(return_value={"ok": True})
        with (
            patch.object(actions_mod, "INGRESS_TOKEN", "bearer-test"),
            patch.object(actions_mod, "_fetch", new=mock_fetch),
        ):
            events = asyncio.run(
                action.run(
                    disp,
                    self._tracker({"guest": "worker-01", "reason": "hung job"}, "s-42"),
                    {},
                )
            )
        self.assertEqual(mock_fetch.await_count, 1)
        self.assertIn("Filed a restart request for worker-01.", disp.messages[-1])
        self.assertIn("Nothing has restarted", disp.messages[-1])
        self.assertEqual(
            events,
            [
                {"event": "slot", "name": "guest", "value": None},
                {"event": "slot", "name": "reason", "value": None},
            ],
        )


if __name__ == "__main__":
    unittest.main()
