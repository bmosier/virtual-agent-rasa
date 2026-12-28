# Virtual Agent (Rasa Open Source) — Deterministic NLU Operations Assistant

[![CI](https://github.com/bmosier/virtual-agent-rasa/actions/workflows/ci.yml/badge.svg)](https://github.com/bmosier/virtual-agent-rasa/actions/workflows/ci.yml)
[![Rasa OSS 3.6.21](https://img.shields.io/badge/Rasa%20OSS-3.6.21%20(Apache--2.0)-5A17EE)](https://github.com/RasaHQ/rasa)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A self-hosted, **deterministic conversational assistant** over live infrastructure telemetry — reproducing **ServiceNow Virtual Agent's** architectural split using 100% open-source, self-owned components:

- A **probabilistic NLU model** (`DIETClassifier` + `RegexFeaturizer` + `FallbackClassifier`) decides *which topic* the operator is asking for and extracts typed entities (`guest`, `service`).
- **Deterministic policies** (`RulePolicy` + `MemoizationPolicy` — deliberately *no* LLM and *no* TEDPolicy in the dialogue path) control every turn, slot-filling form, and fallback.
- **Strict Read-Only / Request-Only Action Boundary:** Every custom action reads live telemetry (`Gatus`, `Proxmox`, `Glances`) or publishes a flat audit request event (`lab.va.request.submitted`) to an event spine. The assistant has **zero credentials or code paths to mutate infrastructure**, by construction.

---

## Architecture

```mermaid
flowchart TB
    subgraph Client["1. Chat Surface"]
        direction LR
        UI["Static Web Chat UI (web/index.html + app.js)"]
    end

    subgraph NLU["2. Rasa Open Source 3.6.21 (REST Webhook Only)"]
        direction LR
        DIET["DIETClassifier + char_wb + RegexFeaturizer + Fallback (0.6)"]
        Rules["RulePolicy + MemoizationPolicy + guest_restart_form"]
        Tracker["PostgreSQL SQLTrackerStore (Survives Restarts)"]
        DIET --> Rules
        Rules <--> Tracker
    end

    subgraph Actions["3. Zero-Dependency Action Server (stdlib + rasa-sdk)"]
        direction LR
        Health["action_lab_health"]
        Guest["action_guest_status + validate_guest_restart_form"]
        Store["action_storage"]
        Route["action_service_url"]
        Req["action_submit_restart_request"]
    end

    subgraph Telemetry["4. Live Infrastructure (Read-Only) & Event Spine"]
        direction LR
        Gatus["Gatus Status API (Read)"]
        PVE["Proxmox VE PVEAuditor Token (Read)"]
        Glances["Glances Host Telemetry (Read)"]
        Spine["Event Ingress -> NATS / Approval Workflow (Request Only)"]
    end

    UI -->|"POST /webhooks/rest/webhook"| DIET
    Rules --> Actions
    Health --> Gatus
    Guest --> PVE
    Store --> Glances
    Req -->|"Flat JSON Request Event"| Spine
```

---

## Why Deliberately Pin Rasa Open Source 3.6.21 (No LLM in the Loop)?

- **No hallucinated actions at 3 AM:** An operations assistant must report *"I couldn't reach Gatus (TimeoutError), so I don't know — that is a failure to read, not a clean bill of health"* rather than improvising or inventing a dialogue path.
- **Self-owned, Apache-2.0, telemetry disabled:** `RASA_TELEMETRY_ENABLED=false` and zero phone-home license keys.
- **Minimal attack surface:** `--enable-api` is omitted so only `POST /webhooks/rest/webhook` is exposed; the action server uses only the Python standard library + stock `rasa/rasa:3.6.21` image (zero custom container builds, zero core/SDK skew).

---

## Quickstart

```bash
git clone https://github.com/bmosier/virtual-agent-rasa.git
cd virtual-agent-rasa

# 1. Run custom action unit tests (zero Rasa or Docker required)
python3 -m unittest discover -s tests -v

# 2. Configure & run the full Rasa + Action Server stack
cp compose/.env.example compose/.env
# Edit compose/.env with your Postgres tracker & read-only telemetry endpoints
docker compose -f compose/docker-compose.yml up -d
```

---

## License

MIT — see [LICENSE](LICENSE).
