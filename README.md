# Voice Trip Planner

A **voice-first, zero-screen trip planner** backed by a Model Context Protocol (MCP) server with a double-entry financial ledger. The traveler speaks naturally, the agent orchestrates MCP tool calls, and the **server — never the language model — owns the money, booking state, and invariants**.

## Core Financial & Safety Guarantees

- **Integer-paise arithmetic:** Every balance, quote, and fee is stored and computed in integer paise; no floating-point math touches money.
- **Double-entry postings:** Every monetary transition is an atomic posting pair that sums to zero.
- **Exact 5-bucket budget partition:** At all times, `available + held + committed + refunds_pending + penalties == initial_budget`.
- **Spoken approval enforcement:** Every money-moving confirmation requires a single-use `approval_token` bound to that exact action, target, trip, and price (with optional Voice PIN, PROCL orthogonal cue lock, and EchoSeal readback).
- **Expiring holds, finite capacity & sagas:** Holds and quotes expire automatically, seat/room capacity is enforced inside `BEGIN IMMEDIATE` transactions, mutations are idempotent, and itinerary changes execute as atomic sagas.
- **RSA-2048 reconciliation certificates:** Receipts are signed over canonical JSON built strictly from persisted SQLite rows, with live tamper verification (`POST /certificate/verify`).

## Setup

Requires **Python 3.11+** and **`git`**.

### 1. Clone the repository

```bash
git clone https://github.com/Shdow-Prajwal/voice-trip-planner.git
cd voice-trip-planner
```

### 2. Create a virtual environment and install dependencies

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

**Linux / macOS (bash/zsh):**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

`.env` is git-ignored and optional. Leave it empty to run the deterministic offline rule-based agent, or add provider keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`) or local Ollama settings (`TRIP_LLM_PROVIDER=ollama`, `OLLAMA_MODEL`) to enable `--llm` and neural voice.

**Optional local speech dependencies** (only needed for `--mic` microphone input, or `pyttsx3` TTS on Linux/macOS; Windows already uses built-in SAPI via `pywin32`):

```bash
# Windows (PowerShell): .venv\Scripts\python.exe -m pip install pyttsx3 SpeechRecognition PyAudio
.venv/bin/python -m pip install pyttsx3 SpeechRecognition PyAudio
```

## Run the Server

**Windows (PowerShell):**

```powershell
$env:TRIP_ALLOW_DEV_TOKEN = "1"
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

**Linux / macOS (bash/zsh):**

```bash
TRIP_ALLOW_DEV_TOKEN=1 .venv/bin/python -m uvicorn app.main:app --port 8000
```

The MCP and JSON endpoints require a bearer token. Configure `TRIP_API_TOKENS="token:user,..."` for custom identities; when unset, the server generates a random per-process token and prints it once to `stderr`. Setting `TRIP_ALLOW_DEV_TOKEN=1` opts into the local convenience token `dev-token` (principal `traveler`); the bundled demo launchers configure this automatically.

Verify the running server:

```bash
# On Windows PowerShell, use curl.exe instead of curl
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/tools -H "Authorization: Bearer dev-token"
```

## Demos & Live Interfaces

Use `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Linux/macOS:

```bash
# Stage launcher: starts a clean server, opens Judge Audit X-Ray (/xray), runs voice/LLM agent
.venv\Scripts\python.exe demo/stage.py --trace

# Adversarial "Break My System" audit demo (feeds /xray live)
.venv\Scripts\python.exe demo/chaos_demo.py

# Full-stack finale: starts the server, runs the judge script over HTTP, verifies /money and signature
.venv\Scripts\python.exe demo/voice_finale.py

# In-process finale: replays the judge script and asserts every rupee figure
.venv\Scripts\python.exe demo/finale_demo.py

# Interactive CLI against a running server (rule-based offline brain)
.venv\Scripts\python.exe -m agent.host

# Interactive CLI with LLM + neural speech + tool trace (add --voice for hands-free mode)
.venv\Scripts\python.exe -m agent.host --llm --tts --mic --trace
```

The scripted judge conversation is [`demo/voice_finale.txt`](demo/voice_finale.txt). With `--llm`, [`agent/llm_brain.py`](agent/llm_brain.py) uses [`demo/agent_system_prompt.md`](demo/agent_system_prompt.md) via **Gemini** (`GEMINI_API_KEY` / `GOOGLE_API_KEY`), **Groq** (`GROQ_API_KEY`), **OpenRouter** (`OPENROUTER_API_KEY`), **OpenAI** (`OPENAI_API_KEY`), or local **Ollama** (`OLLAMA_MODEL`) while the server enforces every balance, quote, approval token, and ledger invariant.

### Browser Endpoints

- `GET /` — Judge Welcome Portal (HTML in browser, JSON service index otherwise).
- `GET /voice` — Screenless **Live Aurora Orb** UI (zero visible text, zero option lists).
- `GET /xray` — **Read-only Judge Audit X-Ray** dashboard (budget partition bar, double-entry journal, approval tokens, saga log, blocked attacks, and live RSA-2048 `+₹1` tamper verifier).
- `GET /money/{trip_id}` and `POST /certificate/verify` — Programmatic balance inspection and signature verification.

When authentication is enabled, open `/xray?token=<bearer>` or `/voice?token=<bearer>` once: the valid token mints a short-lived signed `HttpOnly` cookie so the page's JSON calls stay authenticated without a login screen. For public cloud hosting, set `TRIP_PUBLIC_MCP=1` to open `/mcp` and `/tools` while keeping `/money`, `/xray/state`, and `/xray/stream` scoped to the caller's identity (`TRIP_XRAY_GLOBAL=1` restores an all-trips view for private demos). See [`docs/security.md`](docs/security.md) for the full PIN, PROCL, and certificate-trust rules.

## Voice Trust & Safety Layers

- **GlassEar & Causal Stress Replay** (`app/trust_voice.py`): Derives a deterministic `VoiceSeal` (`Word-NN`) from the ledger SHA-256 chain head, formats `canonical_equation`, front-loads `TrapRadar` `Warning:` clauses, computes causal closure + 3-scenario counterfactual stress replay (`+2h delay`, `+1d shift`, `-24h cancel`), and verifies spoken claims via `verify_spoken_claim`.
- **PROCL & Opt-In EchoSeal** (`app/approvals.py`, `app/trust_voice.py`): Computes Acoustic Confusion Hazard across the 59-city catalog and price/time twins; `PROCL` (`require_procl`, `preferences.procl_lock`, `TRIP_PROCL_LOCK=1`) locks approvals with 1–2 word orthogonal semantic cues, while `EchoSeal` (`require_echo`, `preferences.echo_seal`, `TRIP_ECHO_SEAL=1`) enforces acoustic/anti-parrot readbacks without burning tokens on failure.
- **HDSS Spoken Sequencing & VAD Barge-In** (`app/recommend.py`, `agent/voice.py`): Orders flight playback by Smith's regret-decay rate per TTS second ($\dot{R}_i / T_{\text{TTS}}$), computes dynamic TTS hold windows, and supports microphone RMS energy VAD + keyboard barge-in alongside Server-Direct Approval Readback in `LLMBrain`.
- **Joint Disruption Salvage & MMDS** (`app/saga.py`, `app/trust_voice.py`): Stages atomic multi-leg recovery plans (`staged_plans` + `execute_salvage_plan`) and tracks acknowledged spoken snapshots (`mental_models` + `sync_mental_model`).

## What `"committed"` Means

This is a budget-accounting simulator. `committed` represents funds **allocated to a confirmed booking in this system**, not a charge settled with an external airline. Cancellation fees are funds forfeited; refunds are funds returned to spendable budget. Reconciliation certificates state this explicitly:

> "Live bookings hold ₹26,500, cancellation fees cost ₹500, refunds returned ₹29,500, and ₹13,000 is unallocated."

## MCP Tools (33 Total)

| Tool | Effect on Ledger / State |
|---|---|
| `create_trip` / `get_trip` / `update_budget` | Opens, inspects, or adjusts trip budget via balanced double-entry postings |
| `search_flights` / `search_hotels` / `search_activities` | Read-only; issues expiring quotes, HDSS scarcity ordering, causal stress replay, and capacity |
| `recommend_trip_packages` | Solves budget- and timing-safe Flight + Hotel + Activity bundles in 1 call |
| `preview_budget_impact` | Read-only dry run + causal stress replay for holds, swaps, salvage plans, bookings, and cancellations |
| `request_approval` | Read-only; returns a single-use token + phonetic/`TrapRadar`/`PROCL` phrase (`require_echo`, `require_procl` opt-ins) |
| `hold_flight` / `hold_hotel` | `available` → `held`; reserves one seat/room |
| `confirm_flight` / `confirm_hotel` | `held` → `committed` (requires `approval_token`, optional `voice_pin` / `spoken_echo`) |
| `book_activity` | `available` → `committed` without hold (requires `approval_token`, optional `voice_pin` / `spoken_echo`) |
| `cancel_flight` / `cancel_hotel` / `cancel_activity` | `held` → `available`, or `committed` → refund + fee (requires `approval_token`) |
| `change_flight` / `change_hotel` | Cancel + refund + rebook as a single atomic saga (requires `approval_token`) |
| `settle_refund` | `refunds_pending` → `available`, idempotent once |
| `set_voice_pin` | Locks money-moving approvals behind a spoken 4–8 char/digit PIN |
| `simulate_disruption` | Detects delay/cancellation collisions and computes budget-safe swaps or `salvage_hint` |
| `solve_disruption_salvage` / `execute_salvage_plan` | Joint multi-leg recovery across flight, hotel, and activities (Tiers 0–3) with `staged_plans` + atomic execution |
| `get_itinerary` / `get_budget` / `get_ledger` | Read-only; surfaces `VoiceSeal`, `spoken_equation`, `TrapRadar`; `get_ledger` recomputes from postings |
| `verify_spoken_claim` | Read-only GlassEar auditor checking spoken spent/remaining/destination/fee/`VoiceSeal` claims against SQLite |
| `sync_mental_model` | Mental-Model Diff Synchronization (MMDS): causal diff from last-heard state, 2-number Conservation Beat, and voice comparison branches |
| `issue_certificate` / `export_certificate` / `verify_certificate` | Signs, exports, and verifies RSA-2048 reconciliation certificates |
| `reset_demo_data` | Resets trips, bookings, holds, staged salvage plans, mental models, and audit rows for clean demos; requires `TRIP_ALLOW_DEMO_RESET=1` |

## Protocol Support

| Era | Entry Point | Versions |
|---|---|---|
| Legacy handshake | `initialize` + `notifications/initialized` | `2024-11-05` → `2025-11-25` |
| Modern envelope | `server/discover` | `2026-07-28` |

Transport is Streamable HTTP on `/mcp` (`POST`, `GET`, `DELETE`, CORS + Private Network Access preflight): JSON responses or SSE when the client sends `Accept: text/event-stream`, full `mcp` 2.3.0 `ClientSession.discover()` (`2026-07-28`) compatibility, plus standard MCP `prompts/*` and `resources/*` (`trip://firewall/invariants`, `trip://xray/snapshot`).

## Tests

**Windows (PowerShell):**

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe scripts/check.py
```

**Linux / macOS (bash/zsh):**

```bash
.venv/bin/python -m pytest -q
.venv/bin/python scripts/check.py
```

`data/` and `keys/` are generated at runtime and git-ignored. To rehearse without touching an existing database, point `TRIP_DB` to a temporary path instead of deleting `data/`; see [`docs/operations.md`](docs/operations.md).

**193 tests across 27 test files.** The finale pins every rupee figure: committed **₹26,500**, fees **₹500**, spent **₹27,000**, refunds **₹29,500**, unallocated **₹13,000**, and `spent + unallocated = ₹40,000`.

| File | Coverage |
|---|---|
| `test_ledger` | Balanced postings, partition invariant enforcement, INR formatting |
| `test_lifecycle` | Budget refusal, idempotent retry, hold expiry, illegal state transitions |
| `test_approval` | Action-, trip-, target-, amount-, and time-bound single-use approval tokens |
| `test_capacity` | Capacity accounting and concurrent threads racing for the last seat |
| `test_refunds` | Pending refunds non-spendable; single-settlement enforcement |
| `test_saga_failures` | Injected provider faults leave original bookings intact and audited |
| `test_temporal` | Flight vs hotel checkout alignment, trip windows, consistent itineraries |
| `test_auth` | Bearer tokens, trip ownership, browser `Origin` allow-list |
| `test_idempotency` | Key reuse with mismatched arguments rejected; retention sweep |
| `test_property` | Randomized action sequences preserve the exact budget partition |
| `test_agent` | Spoken script drives tool calls and reaches pinned figures |
| `test_finale` | End-to-end tool replay pinning every rupee figure and approval token |
| `test_llm_brain` | Gemini + OpenRouter tool-calling loops, schema sanitization, approval & error paths |
| `test_voice` | Speech fallback to text, Gemini TTS fallback & retry, host loop, and CLI |
| `test_server` | Handshake, `server/discover`, `tools/list`, `isError`, auth |
| `test_xray` | Live Judge Audit X-Ray snapshot, transcript feed, SSE stream, Origin/disable guards |
| `test_inventory_expanded` | 59-city network, dynamic deterministic flights/hotels/activities, DEL→BLR refusal |
| `test_disruption_and_pin` | Spoken Voice PIN enforcement, live disruption detection, atomic recovery saga |
| `test_recommend` | Deterministic flight comparison phrasing (`more` vs `less`) |
| `test_mcp_interop` | Official `mcp` 2.3.0 SDK client over live HTTP |
| `test_public_mcp` | Open `TRIP_PUBLIC_MCP=1` mode: CORS/PNA, `GET`/`DELETE /mcp`, stateless search, opt-in `reset_demo_data`, `2026-07-28` `discover()` |
| `test_security_hardening` | Forged-header bypass blocked, signed UI cookies, session ownership, 413 body cap, PIN lockout, public wipe gate |
| `test_judge_experience` | JSON floats, aliases, multi-package solver, `update_budget`, dry-run preview, hash chains, concurrent stress, fuzz invariants |
| `test_root_cause_fixes` | Audit regressions: per-trip `verify_ledger`, read-only `xray.snapshot`, ownership/`budget_paise` guards, legacy DB migration, deferred-refund swaps, MCP strictness, PIN redaction |
| `test_glass_ear_salvage_echo` | GlassEar (`VoiceSeal`, `canonical_equation`, `TrapRadar`, `verify_spoken_claim`), PROCL, HDSS + causal stress replay, MMDS, VAD barge-in, Joint Disruption Salvage, EchoSeal |
| `test_qa_defects` | Black-box QA pass regressions: PIN replacement/lockout, PROCL cue enforcement, trusted certificate key check, principal-scoped `/money`, `/xray`, and MCP sessions |
| `test_qa_defects_round3` | Round 3 QA regressions: CORS/auth/MCP hardening, tool boundary guards, and edge-case invariants |

## Documentation

| File | Purpose |
|---|---|
| [`docs/operations.md`](docs/operations.md) | Running the server, environment variables, pre-demo checks, clean runs, and cloud deployment |
| [`docs/developer.md`](docs/developer.md) | Module layout, ledger invariants, adding MCP tools, and test architecture |
| [`docs/security.md`](docs/security.md) | Voice PIN, PROCL cue locks, certificate trust, identity scoping, and MCP session binding |
| [`docs/troubleshooting.md`](docs/troubleshooting.md) | Observed symptoms, root causes, fixes, and deliberate limits |
| [`docs/NOVEL_NO_SCREEN_TECHNIQUES.md`](docs/NOVEL_NO_SCREEN_TECHNIQUES.md) | Design specification for PROCL, HDSS, GlassEar, TrapRadar, MMDS, and Joint Disruption Salvage |

## Repository Layout

```text
app/
  config.py          TTLs, policy, capacity, auth, settlement mode
  money.py           integer paise parsing and Indian formatting
  errors.py          error taxonomy with speakable messages
  db.py              schema, serialised transactions, ledger verification
  ledger.py          balanced postings, bucket partition, reporting
  inventory.py       seeded providers + expiring quotes
  capacity.py        seats/rooms/slots, reserve/release/promote
  approvals.py       spoken-confirmation tokens bound to amount and target (+ optional EchoSeal)
  faults.py          opt-in provider faults for tests
  audit_persist.py   durable rejected-action log (outside rollback)
  bookings.py        hold/confirm/cancel state machine, refunds, expiry sweep
  trips.py           trip aggregate, budget guard, temporal constraints, status
  saga.py            change-of-mind orchestration + Joint Disruption Salvage (`staged_plans`)
  recommend.py       deterministic ranking, HDSS sequencing, Pareto front, explanations
  trust_voice.py     GlassEar, PROCL, Causal Stress Replay, MMDS & EchoSeal verifier
  certificate.py     reconciliation payload + RSA-2048 signing
  xray.py            read-only judge audit snapshot for /xray
  xray_ui.py         self-contained offline HTML/JS for Judge Audit X-Ray
  voice_ui.py        self-contained zero-text /voice Live Aurora Orb HTML/JS
  voice_web.py       /voice session manager and Gemini TTS audio bridge
  tools.py           33 MCP tools, approval enforcement, ownership
  mcp.py             JSON-RPC 2.0, both protocol eras (`2024-11-05`..`2025-11-25` & `2026-07-28`)
  main.py            FastAPI app, auth, Origin/PNA checks, SSE, /xray, /voice, /mcp
agent/
  api.py             HttpApi (MCP) and InProcessApi
  brain.py           deterministic rule-based conversation policy
  llm_brain.py       optional Gemini / Groq / OpenRouter / OpenAI / Ollama LLM brain
  voice.py           Gemini Neural TTS/STT, Groq Whisper STT, Windows SAPI/pyttsx3, and text fallback
  host.py            the loop and CLI (--llm, --tts, --mic, --voice, --fast-tts, --trace)
demo/
  stage.py           one-command stage launcher (MCP + /xray + voice/LLM/chaos)
  chaos_demo.py      adversarial "Break My System" audit demo
  voice_finale.py    full-stack judge finale runner over HTTP
  finale_demo.py     in-process judge finale with exact rupee assertions
  voice_finale.txt   scripted traveler utterances for the finale
  agent_system_prompt.md  system prompt for --llm mode
docs/
  operations.md      run it, configure it, check it, clean run
  developer.md       invariants, adding a tool, test map
  security.md        PIN, PROCL, certificate trust, identity scoping, session binding
  troubleshooting.md symptoms, causes, fixes, deliberate limits
  NOVEL_NO_SCREEN_TECHNIQUES.md  design specification for voice-only techniques
scripts/
  check.py           suite + both demos in one command, one exit status
.mcp.json          public MCP client configuration pointing at the Render /mcp endpoint
.env.example         sample environment variables for optional LLM and voice keys
requirements.txt     pinned Python dependencies
Dockerfile           container build with TRIP_PUBLIC_MCP=1 for cloud deployment
render.yaml          Render blueprint (free web service, /health check, TRIP_PUBLIC_MCP=1, TRIP_ALLOW_DEMO_RESET=1, TRIP_XRAY_GLOBAL=1)
Procfile             process entrypoint for Railway / buildpack platforms
```

## Deployment & Scope Limits

- **Cloud deployment:** Ready for container or PaaS deployment via [`Dockerfile`](Dockerfile), [`render.yaml`](render.yaml), and [`Procfile`](Procfile) (`TRIP_PUBLIC_MCP=1`, `/health` check).
- **Simulated providers:** Search results come from a deterministic simulator (`"provider": "simulator"`); no live airline/hotel inventory is claimed.
- **Optional keys:** The server, test suite, and rule-based CLI (`agent/brain.py`) run fully offline with **no API key required**. LLM mode (`--llm`), Gemini Neural TTS/STT, and Groq Whisper STT require their respective API keys or local Ollama.
- **Out of scope:** Group cost-splitting, multi-currency/FX, email delivery, and PDF receipts are not implemented.
- **Key management:** RSA signing keys are generated into `keys/` (git-ignored). Set `TRIP_KEY_PASSPHRASE` to encrypt the private key at rest; production deployments should use a KMS and publish the public key out of band.
