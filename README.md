# WarrantyLens Backend

Voice-first warranty claim capture and supplier cost recovery for automotive after-sales, built on the
**Gemini Live API**, **FastAPI** and **PostgreSQL**.

A mechanic talks (Tamil, Hindi, English, Tanglish, Hinglish) while working. The **Claim Intake Agent**
captures the claim, asks for anything missing, traces the part to its supplier and batch, runs every
warranty / duplicate / contract rule **in code**, reads the claim back, files it after an explicit yes,
and routes supplier recovery to a manager for approval.

> Design rule: the model understands and converses; every part number, supplier, batch, amount and claim
> number comes from the tool layer. The model never generates them.

## Architecture

```
Mechanic device (mic / speaker)
   │  WebSocket  /api/v1/voice/sessions   PCM16 16 kHz up · PCM16 24 kHz down · JSON events
   ▼
GeminiLiveVoiceGateway ◀──────────────▶ Gemini Live API (native audio + function calling)
   │ tool calls
   ▼
ToolExecutor ─▶ WarrantyClaimIntakeWorkflow (claim draft state machine + confirmation gate)
                   │
                   ├─ ClaimAdjudicationService  (customer warranty, duplicates, odometer, value, confidence)
                   ├─ ClaimFilingService        (auto-file or hold for manager review)
                   ├─ SupplierRecoveryWorkflow  (contract terms → recoverable amount, always pending approval)
                   └─ domain/rules.py           (pure deterministic business rules)
   │
   ▼
PostgreSQL  ── build records, contracts, warranties, claims, recoveries, approvals, audit trail
   │
   ▼
ManagerApprovalWorkflow · Dashboard metrics · Supplier Quality Insights · live event stream
```

### Project layout

| Path | Purpose |
|---|---|
| `app/agent/live_gateway.py` | Gemini Live bridge: audio relay, transcripts, tool calls, turn latency, token cost |
| `app/agent/intake_workflow.py` | `WarrantyClaimIntakeWorkflow`: one per conversation; backs every agent tool |
| `app/agent/claim_draft.py` | Draft state machine: `COLLECTING → AWAITING_CONFIRMATION → SUBMITTED` |
| `app/agent/tools.py` | Function declarations sent to Gemini + `ToolExecutor` (timing, audit, error isolation) |
| `app/agent/prompts.py` | System instruction for the Claim Intake Agent |
| `app/domain/rules.py` | Pure business rules (warranty, supplier recovery, odometer, exception routing) |
| `app/services/` | Adjudication, filing, supplier recovery, manager approval, metrics, supplier quality, audit trail |
| `app/models/` | SQLAlchemy models (reference data, claims, operations) |
| `app/api/routes/` | REST + WebSocket endpoints |
| `app/db/seed.py` | Synthetic demo data for the three demo scenarios |
| `app/static/console.html` | Built-in mechanic + manager test console |

### Agent tools

| Tool | What it does |
|---|---|
| `capture_claim_details` | Records/corrects heard fields (latest value wins); resolves vehicle, part, supplier, batch from build records; returns missing fields and issues to clarify. When the draft is complete it also validates every rule and returns the read-back in the same call (one model round trip) |
| `lookup_vehicle_build_record` | Vehicle, warranty plan and fitted parts with supplier and batch |
| `verify_customer_warranty` | Period, mileage, part exclusions |
| `detect_duplicate_claim` | Same part on the same vehicle within the duplicate window |
| `evaluate_supplier_recovery` | Supplier contract coverage, recoverable part/labour amounts, submit-by date |
| `prepare_claim_readback` | Full validation; returns the read-back script and a one-time token; blocks duplicates |
| `submit_warranty_claim` | Files only with a valid token, unchanged draft, and a mechanic turn after the read-back |
| `discard_claim_draft` | Start over before filing |
| `void_filed_claim` | **Undo after filing**: two-step (spoken read-back, then explicit yes); withdraws the pending supplier recovery and approvals; own claims within 30 minutes. Managers can void any claim via `POST /claims/{number}/void` |

### Guardrails enforced in code (not by prompt)

* No read-back while a mandatory field is missing (vehicle, part, odometer, cause, cause category).
* Any change after the read-back invalidates it; the claim filed is exactly the one confirmed.
* `submit_warranty_claim` is refused unless the mechanic spoke (or tapped Confirm) **after** the read-back,
  so the model cannot read back and file in the same turn.
* Duplicates are blocked, with nothing filed. A genuine repeat failure can only go to manager review.
* Exceptions (out of warranty, part not covered, accident/misuse, low confidence, high value, odometer
  inconsistency) hold the claim as `PENDING_REVIEW`.
* Supplier recovery is created as `PENDING_APPROVAL` and only reaches `SUBMITTED_TO_SUPPLIER` on manager approval.
* Undo (`void_filed_claim`) has the same gate: it needs a spoken read-back and a mechanic turn after it, and a
  recovery already sent to the supplier can only be handled by a manager.
* Every agent action, human step, tool latency and turn latency is written to `agent_events`.

## Run locally

Requires Python 3.12+ and PostgreSQL (or Docker).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env      # then set DATABASE_URL and GOOGLE_CLOUD_PROJECT
gcloud auth application-default login                    # Vertex AI credentials (one time)
gcloud auth application-default set-quota-project YOUR_PROJECT_ID
.\.venv\Scripts\python.exe -m scripts.init_db --reset    # creates the DB, tables and demo data
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

* Console (mechanic voice + manager dashboard): http://localhost:8000/
* OpenAPI docs: http://localhost:8000/docs
* Health: http://localhost:8000/health

With Docker: `docker compose up --build` (Postgres on host port 5433, API on 8000).

Run `python -m scripts.init_db --reset` before each demo for a clean state (next claim = **W-2041**).

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

The suite (SQLite in a temp dir, no network) covers the rules, all three demo scenarios with their pass
criteria, and the voice gateway driven by simulated Gemini Live messages, including the confirmation gate.

## Evals: noise resilience, accuracy, cost and latency

`evals/` measures the real voice agent end to end, which is what the judges asked for: concrete numbers, not a
feature list. Each case in `evals/datasets/claims_v1.jsonl` (22 cases across Tanglish, Hinglish, Tamil script, Hindi
script and English, including corrections, missing fields, duplicates, out-of-warranty, high-value, accident and
excluded parts) is played to Gemini Live by a scripted mechanic. The agent's tool calls run against a freshly seeded,
isolated database, and the outcome is scored field by field.

| Mode | What it exercises | Needs key |
|---|---|---|
| `oracle` | Dataset, rules and scoring with perfect extraction (harness sanity check) | no |
| `text` | Gemini Live reasoning and tool calling with typed turns | yes |
| `audio` | Full voice path: speech → PCM 16 kHz stream → Live VAD → tools, optionally mixed with workshop noise at a target SNR | yes |

```powershell
python -m evals.run --mode oracle
python -m evals.run --mode text --label baseline
python -m evals.run --mode audio --snr clean,20,10,5,0 --noise workshop_mix --label noise-sweep
python -m evals.run --mode audio --snr 5 --noise real --label real-garage
python -m evals.report compare evals/results/<runA> evals/results/<runB>
```

Each run writes `evals/results/<run_id>/report.md` (headline table by condition, field accuracy, a breakdown by
language and scenario tag, and every failure with its transcript and tool trace), plus `summary.json`,
`results.jsonl` and `performance-*.json`.

**Metrics:** claim success, field accuracy (vehicle, part, odometer, cause), outcome accuracy (filed, duplicate
blocked, held for review), **wrong claims filed** (the critical safety metric, which must stay 0), premature submits
blocked by the confirmation gate, VAD fallback turns (the Live VAD missed end of speech in noise), first-audio latency
p50/p95 (from the end of the mechanic's speech to the agent's first audio), seconds per claim, and ₹ per claim from
the Live API's per-modality token usage.

**Speech and noise sources (real recordings take priority):**
- Speech: `evals/audio/recorded/<case_id>/turn1.wav`, `turn2.wav`, `confirm.wav` and `fallback.wav`, recorded by a
  real mechanic on a phone (any sample rate, mono). Missing clips fall back to Gemini TTS, cached in `evals/audio/cache/`.
- Noise: `evals/audio/noise/<profile>*.wav`, e.g. a compressor, impact wrench or engine idle recorded in a real
  garage. `--noise real` uses any file there. Without recordings, synthetic profiles are used and the report says so.
- SNR is set from the active-speech RMS, so "5 dB" means the same thing for every clip.

**Accuracy loop:** run a baseline, read the Failures section, then change one thing at a time (the system prompt in
`app/agent/prompts.py`, part aliases in the seed or registry, tool descriptions in `app/agent/tools.py`). Re-run
with a new `--label` and `compare`. Use `--repeat 3` before you trust a difference, because Live output varies
between runs. Add every real field failure as a new case in the dataset.

**Cost:** the per-modality USD rates in `.env` (`GEMINI_*_COST_PER_MTOK`) are placeholders. Set them from Google's
current Gemini Live pricing before quoting ₹ per claim.

### Batch traceability and performance endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/traceability/batches` | Failure rate for every part batch, worst first |
| GET | `/api/v1/traceability/batches/{batch_code}` | Forward trace: vehicles built with the batch, failures, the at-risk (not yet failed) list, recovery exposure |
| GET | `/api/v1/traceability/vehicles/{identifier}` | Reverse trace: vehicle part → supplier, batch, serial, contract |
| GET | `/api/v1/dashboard/performance` | Per-claim cost and latency percentiles from recorded voice sessions |

Batch **B-17** (Meenakshi starter motors) is fitted to 8 vehicles in the seeded fleet. `tests/test_traceability.py`
validates these queries against known ground truth (forward and reverse traces agree, failure counts and at-risk
lists match the seed).

## Demo scenarios (seeded data)

| # | Mechanic | Vehicle | Say | Expected |
|---|---|---|---|---|
| 1 | M-101 Murugan (Tamil) | `TN 09 AB 1234` | "Starter motor replace pannen, odometer 42,000… illa 43,000 km" → agent asks cause → "worn out" → read-back → "aama correct" | Odometer 43,000 captured, **W-2041 filed**, **Rs 4,200 recoverable** from Meenakshi Auto Electricals (batch B-17), sent for approval |
| 2 | M-102 Rahul (Hindi) | `MH 12 CD 5678` | "Clutch plate badla, 51,800 km, slipping kar raha tha" | Duplicate of **W-2040** detected, nothing filed |
| 3 | M-103 Priya (English) | `KA 05 EF 9012` | "Alternator replaced at 98,500 km, not charging" | Out of warranty → held for manager → approve/reject on the dashboard; mechanic is notified by voice |

Bonus: `GET /api/v1/insights/supplier-quality?translate=true` flags **batch B-17 starter motors failing early**
and translates the alert to the supplier's language (Tamil) with Gemini.

## API overview

| Method | Path | Purpose |
|---|---|---|
| WS | `/api/v1/voice/sessions?mechanic=M-101` | Live voice session (Gemini Live) |
| GET | `/api/v1/agent/tools` | Function declarations |
| POST | `/api/v1/agent/sessions` | Open a REST agent session (tests, scripted demo, fallback) |
| POST | `/api/v1/agent/sessions/{id}/tools/{tool}` | Invoke a tool through the same executor |
| POST | `/api/v1/agent/sessions/{id}/utterances` · `/confirm` | Record a mechanic turn / device confirm |
| GET | `/api/v1/claims` · `/claims/{number}` | Claims (with validation snapshot) |
| GET | `/api/v1/recoveries` | Supplier recoveries |
| GET | `/api/v1/approvals` | Manager queue (`status`, `request_type` filters) |
| POST | `/api/v1/approvals/{id}/decision` | `{"decision": "APPROVE"|"REJECT", "manager_name": "...", "notes": "..."}` |
| GET | `/api/v1/dashboard/summary` · `/latency` · `/events` | KPIs, latency per turn/tool, audit timeline |
| WS | `/api/v1/dashboard/stream` | Live audit events |
| GET | `/api/v1/insights/supplier-quality` | Batch early-failure report |
| GET | `/api/v1/insights/roi?claims_per_month=10000` | ROI and unit economics: measured data plus labelled assumptions, projected to a monthly volume |
| POST | `/api/v1/claims/{number}/void` | Manager undo (`{"reason": "..."}`) |
| GET | `/api/v1/reference/{mechanics,vehicles,suppliers}` · `/vehicles/{id}/build-record` | Reference data |

### Voice WebSocket protocol

Client → server: binary PCM16 mono 16 kHz audio; `{"type":"text","text":"..."}`; `{"type":"confirm"}`;
`{"type":"audio_stream_end"}`; `{"type":"end"}`.

Server → client: binary PCM16 mono 24 kHz agent speech; JSON `session_started`, `transcript`
(`role`: mechanic|agent), `claim_draft`, `tool_call`, `tool_result`, `interrupted` (flush playback),
`turn_complete` (`latency_ms`), `notification`, `error`, `session_ended`.

## Configuration notes

* **Gemini backend:** `GEMINI_BACKEND=vertex` (default in `.env.example`) calls Gemini on Vertex AI in your Google
  Cloud project, billed to its billing account. Text and TTS use `GOOGLE_CLOUD_LOCATION=global`; the Live API needs a
  regional endpoint, `GOOGLE_CLOUD_LIVE_LOCATION=asia-south1` (Mumbai, ~300 ms faster than us-central1 from India).
  `GEMINI_BACKEND=api_key` with `GEMINI_API_KEY` uses Google AI Studio instead.
* **Models:** `gemini-3.8-live` (voice), `gemini-3.8-flash` (supplier alerts), `gemini-2.5-flash-tts` (eval voices).
  `python -m evals.latency_bench` compares models and regions.
* Cost per claim: Live API token usage × the per-modality `GEMINI_*_COST_PER_MTOK` rates (set to gemini-3.8-live list
  prices; update them if the model or prices change).
* Schema is created with `create_all`. For production, add Alembic migrations.

## Planned for production

Authentication and role-based access (manager endpoints already support `X-API-Key`), Alembic migrations,
Redis/PubSub event bus for multi-instance, Live session resumption, DMS/ERP integration.

## Deploy (Cloud Run + Cloud SQL, Mumbai)

```powershell
.\scripts\deploy_cloud_run.ps1             # first time: APIs, Cloud SQL, secrets, service account, deploy
.\scripts\deploy_cloud_run.ps1 -SkipInfra  # later: redeploy code only
```

* Gemini runs on Vertex AI with the service account's identity: no API key anywhere.
* The DB password and the demo access code are generated, stored in Secret Manager, and kept locally under
  `%LOCALAPPDATA%\WarrantyLens\`. The access code is needed for voice sessions and manager actions in the console.
* Cost controls: 1 instance max, scale to zero, 5-minute cap per voice session, smallest Cloud SQL tier.
* `.gcloudignore` / `.dockerignore` keep `.env`, evals and tests out of the build.
