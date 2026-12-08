# Voice Trip Planner

A **voice-first trip planner** with no interface but speech. The traveler talks; an
agent calls MCP tools; the server — not the language model — owns the money, the
booking state, and the invariants.

Built to a written PRD that is not part of this repository. The plan, the deliberate
corrections to that PRD, and the review response are in
[`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md); the build log is
[`PROGRESS.md`](PROGRESS.md). Operator and developer notes live in [`docs/`](docs/).

- Money is **integer paise** end to end; no float touches a balance.
- Every money move is a **posting pair that sums to zero**.
- Buckets always partition the budget:
  `available + held + committed + refunds_pending + penalties == initial_budget`.
- Every commitment needs a **spoken approval token** bound to that exact price.
- Holds expire, capacity is finite, mutations are **idempotent**, changes are **sagas**.
- The receipt is an **RSA-signed reconciliation certificate** built only from database rows.

## Docs

| File | For |
|---|---|
| [`docs/operations.md`](docs/operations.md) | running it, every environment variable, pre-demo checks, clean run |
| [`docs/developer.md`](docs/developer.md) | layout, the money rules, how to add a tool, the test map |
| [`docs/troubleshooting.md`](docs/troubleshooting.md) | symptoms, causes and fixes, plus the deliberate limits |
| [`docs/security.md`](docs/security.md) | Voice PIN, PROCL cue locks, certificate trust, identity scoping, and MCP session binding |
| [`docs/NOVEL_NO_SCREEN_TECHNIQUES.md`](docs/NOVEL_NO_SCREEN_TECHNIQUES.md) | design specification for PROCL, HDSS, GlassEar, TrapRadar, MMDS, and Joint Disruption Salvage |

## Setup

Requires Python 3.11+ and `git`.

```bash
git clone https://github.com/Shdow-Prajwal/voice-trip-planner.git
cd voice-trip-planner
```

Create a virtual environment and install dependencies:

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

`.env` is git-ignored and optional: leave it blank for the offline rule-based agent, or add keys (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`) or local Ollama settings (`TRIP_LLM_PROVIDER=ollama`, `OLLAMA_MODEL`) for `--llm` and neural voice.

Optional local speech packages (only needed for `--mic` microphone capture, or `pyttsx3` TTS on Linux/macOS; Windows already uses built-in SAPI via `pywin32`):

```bash
# Windows (PowerShell): .venv\Scripts\python.exe -m pip install pyttsx3 SpeechRecognition PyAudio
.venv/bin/python -m pip install pyttsx3 SpeechRecognition PyAudio
```

## Run it

**Windows (PowerShell):**

```powershell
$env:TRIP_ALLOW_DEV_TOKEN = "1"
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

**Linux / macOS (bash/zsh):**

```bash
TRIP_ALLOW_DEV_TOKEN=1 .venv/bin/python -m uvicorn app.main:app --port 8000
```

The MCP endpoint requires a bearer token. Set `TRIP_API_TOKENS="token:user,..."`;
without it the server generates a random per-process token and prints it once to
stderr. For a fixed local token, set `TRIP_ALLOW_DEV_TOKEN=1` and use `dev-token`
(principal `traveler`); the bundled demo launchers do this for you.

```bash
# On Windows PowerShell, use curl.exe instead of curl
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/tools -H "Authorization: Bearer dev-token"
```

## Talk to it

Use `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Linux/macOS:

```bash
# stage launcher: starts clean server, opens Judge Audit X-Ray (/xray), runs voice/LLM agent
.venv/Scripts/python.exe demo/stage.py --trace

# adversarial "Break My System" audit demo (feeds /xray live)
.venv/Scripts/python.exe demo/chaos_demo.py

# full stack: starts the server, runs the judge's script through the agent
.venv/Scripts/python.exe demo/voice_finale.py

# same conversation in-process, asserts every rupee figure
.venv/Scripts/python.exe demo/finale_demo.py

# interactive, your own words (rule-based offline brain; requires a running server)
.venv/Scripts/python.exe -m agent.host

# interactive with LLM + speech + tool trace (add --voice for hands-free without terminal transcript)
.venv/Scripts/python.exe -m agent.host --llm --tts --mic --trace
```

The judge script is [`demo/voice_finale.txt`](demo/voice_finale.txt). Every line is a
traveler utterance; the agent decides which tools to call from the results it gets
back. With `--llm`, [`agent/llm_brain.py`](agent/llm_brain.py) uses
[`demo/agent_system_prompt.md`](demo/agent_system_prompt.md) via Gemini
(`GEMINI_API_KEY` / `GOOGLE_API_KEY`), Groq (`GROQ_API_KEY`), OpenRouter
(`OPENROUTER_API_KEY`), OpenAI (`OPENAI_API_KEY`), or local Ollama (`OLLAMA_MODEL`)
while the server still owns every balance, quote, approval token, and ledger invariant.

For browser access:
- `GET /` serves the Judge Welcome Portal.
- `GET /voice` serves the screenless **Live Aurora Orb** UI (zero visible text or option lists).
- `GET /xray` serves the **read-only Judge Audit X-Ray** dashboard (budget partition bar,
  double-entry journal, approval tokens, saga log, blocked attacks, and a live RSA-2048
  `+₹1` tamper verifier) while the traveler remains 100% screenless.

When auth is enabled, open `/xray?token=<bearer>` or `/voice?token=<bearer>` once:
the valid token mints a short-lived signed HttpOnly cookie so the page's own JSON
calls stay authenticated without a login screen.

## Tests

```bash
.venv/Scripts/python.exe -m pytest -q

# the suite plus finale and chaos demos, one exit status (the local stand-in for CI)
.venv/Scripts/python.exe scripts/check.py
```

`data/` and `keys/` are generated at runtime and git-ignored. For a rehearsal that does
not touch an existing database, point `TRIP_DB` elsewhere instead of deleting; see
[`docs/operations.md`](docs/operations.md).

179 tests across 26 test files. The finale pins every figure: committed **₹26,500**, fees **₹500**,
spent **₹27,000**, refunds **₹29,500**, unallocated **₹13,000**, and
`spent + unallocated = ₹40,000`.

| File | What it proves |
|---|---|
| `test_ledger` | postings balance; invariant rejects a broken entry; formatting |
| `test_lifecycle` | budget refusal, idempotent retry, hold expiry, illegal transitions |
| `test_approval` | tokens are action-, trip-, target-, amount- and time-bound, single use |
| `test_capacity` | capacity accounting, and two threads racing for the last seat |
| `test_refunds` | pending refunds are not spendable; settlement happens once |
| `test_saga_failures` | injected provider faults leave the original booking intact and are audited |
| `test_temporal` | flights vs hotel checkout, trip window, consistent itineraries |
| `test_auth` | bearer tokens, trip ownership, Origin allow-list |
| `test_idempotency` | key reuse with different arguments is refused; retention sweep |
| `test_property` | 20 randomized action sequences keep the partition exact |
| `test_agent` | the spoken script drives real tool calls and reaches the pinned figures |
| `test_finale` | end-to-end tool replay pinning every rupee figure and approval token |
| `test_llm_brain` | Gemini + OpenRouter tool-calling loops, schema sanitization, approval & error paths |
| `test_voice` | speech falls back to text; Gemini TTS fallback & retry; the host loop and CLI behave |
| `test_server` | handshake, `server/discover`, `tools/list`, `isError`, auth |
| `test_xray` | live Judge Audit X-Ray snapshot, transcript feed, SSE stream, Origin/disable guards |
| `test_inventory_expanded` | 59-city network, dynamic deterministic flights/hotels/activities, DEL→BLR refusal |
| `test_disruption_and_pin` | spoken Voice PIN enforcement, live disruption detection, atomic recovery saga |
| `test_recommend` | deterministic flight comparison phrasing (`more` vs `less`) |
| `test_mcp_interop` | the official `mcp` 2.3.0 SDK client, over real HTTP |
| `test_public_mcp` | open `TRIP_PUBLIC_MCP=1` mode: no auth, CORS/PNA, `GET`/`DELETE /mcp`, stateless search, opt-in `reset_demo_data`, live `mcp` 2.3.0 `2026-07-28` `discover()` |
| `test_security_hardening` | forged-header bypass blocked, signed UI cookies, session ownership, 413 body cap, PIN lockout, public wipe gate |
| `test_judge_experience` | JSON floats, aliases, multi-package solver, `update_budget`, dry-run preview, hash chains, concurrent stress, fuzz invariants |
| `test_root_cause_fixes` | Wave 1 & 2 audit regressions: per-trip `verify_ledger`, read-only `xray.snapshot`, ownership/`budget_paise` guards, legacy DB migration, zero-paise refunds, certificate statements & key regen, deferred-refund swaps, MCP strictness/`ToolError.hint`/PNA/origins, PIN redaction, money/inventory/recommend edges, Brain & LLMBrain rollback/schemas |
| `test_glass_ear_salvage_echo` | GlassEar (`VoiceSeal`, `canonical_equation`, `TrapRadar`, `verify_spoken_claim`), PROCL orthogonal confirmation locking, Smith-rule HDSS + causal closure stress replay, MMDS mental-model diffs & branches, Server-Direct readback, VAD barge-in, Joint Disruption Salvage, and Opt-In EchoSeal |
| `test_qa_defects` | black-box QA pass regressions: PIN replacement/lockout, PROCL cue enforcement, trusted certificate key check, principal-scoped `/money`, `/xray`, and MCP sessions |

## Tools (33 total)

| Tool | Money effect |
|---|---|
| `create_trip` / `get_trip` / `update_budget` | opens, inspects, or safely adjusts the budget via balanced double-entry postings |
| `search_flights` / `search_hotels` / `search_activities` | none; issues quotes, HDSS scarcity ordering, causal stress replay, and capacity |
| `recommend_trip_packages` | solves budget- & timing-safe Flight + Hotel + Activity bundles in 1 call |
| `preview_budget_impact` | read-only dry run + causal stress replay for holds, swaps, salvage plans, bookings, and cancellations |
| `request_approval` | none; returns a token + phonetic/TrapRadar/PROCL phrase (`require_echo`, `require_procl` opt-ins) |
| `hold_flight` / `hold_hotel` | available → held, reserves one seat/room |
| `confirm_flight` / `confirm_hotel` | held → committed (needs `approval_token`, optional `voice_pin` / `spoken_echo`) |
| `book_activity` | available → committed, no hold (needs `approval_token`, optional `voice_pin` / `spoken_echo`) |
| `cancel_flight` / `cancel_hotel` / `cancel_activity` | held → available; or committed → refund + fee (needs `approval_token`) |
| `change_flight` / `change_hotel` | cancel + refund + rebook as one saga (needs `approval_token`) |
| `settle_refund` | refunds_pending → available, once |
| `set_voice_pin` | locks money-moving approvals behind a spoken 4–8 char/digit PIN |
| `simulate_disruption` | detects delay/cancellation collisions and computes budget-safe swaps (or `salvage_hint`) |
| `solve_disruption_salvage` / `execute_salvage_plan` | joint multi-leg recovery across flight, hotel, and activities (Tiers 0–3) with `staged_plans` + atomic execution |
| `get_itinerary` / `get_budget` / `get_ledger` | none; surfaces `VoiceSeal`, `spoken_equation`, `TrapRadar`; `get_ledger` recomputes from postings |
| `verify_spoken_claim` | none; GlassEar read-only auditor checking spoken spent/remaining/destination/fee/VoiceSeal claims against SQLite |
| `sync_mental_model` | Mental-Model Diff Synchronization (MMDS): causal diff from last-heard state, 2-number Conservation Beat, and voice comparison branches |
| `issue_certificate` / `export_certificate` / `verify_certificate` | none; signs / writes / checks |
| `reset_demo_data` | resets trips, bookings, holds, staged salvage plans, mental models, and audit rows for clean judge demos; requires `TRIP_ALLOW_DEMO_RESET=1` |

## Voice Trust & Safety Layers

- **GlassEar & Causal Stress Replay** (`app/trust_voice.py`): derives a deterministic `VoiceSeal` (`Word-NN`) from the ledger SHA-256 chain head, formats `canonical_equation`, front-loads `TrapRadar` `Warning:` clauses, computes causal closure + 3-scenario counterfactual stress replay (`+2h delay`, `+1d shift`, `-24h cancel`), and verifies spoken claims via `verify_spoken_claim`.
- **PROCL & Opt-In EchoSeal** (`app/approvals.py` & `app/trust_voice.py`): computes Acoustic Confusion Hazard across the 59-city catalog and price/time twins; `PROCL` (`require_procl`, `preferences.procl_lock`, `TRIP_PROCL_LOCK=1`) locks approvals with 1–2 word orthogonal semantic cues, while `EchoSeal` (`require_echo`, `preferences.echo_seal`, `TRIP_ECHO_SEAL=1`) enforces acoustic/anti-parrot readbacks without burning tokens on failure.
- **HDSS Spoken Sequencing & VAD Barge-In** (`app/recommend.py` & `agent/voice.py`): orders flight playback by Smith's regret-decay rate per TTS second ($\dot{R}_i / T_{\text{TTS}}$), computes dynamic TTS hold windows, and supports microphone RMS energy VAD + keyboard barge-in with interrupt callbacks alongside Server-Direct Approval Readback in `LLMBrain`.
- **Joint Disruption Salvage & MMDS** (`app/saga.py` & `app/trust_voice.py`): stages atomic multi-leg recovery plans (`staged_plans` + `execute_salvage_plan`) and tracks acknowledged spoken snapshots (`mental_models` + `sync_mental_model`).

`GET /money/{trip_id}` and `POST /certificate/verify` exist for judges who want to check
the numbers without speaking. `/health` is public. With auth enabled, `/mcp`, `/tools`,
`/money`, `/xray/state`, `/xray/stream`, and `/voice/*` require a bearer token; opening
`/voice?token=<bearer>` or `/xray?token=<bearer>` exchanges it for a signed HttpOnly
cookie so the page itself can call its JSON endpoints. Set `TRIP_PUBLIC_MCP=1` for open
public cloud hosting: the MCP tools stay open, while `/money`, `/xray/state` and
`/xray/stream` still require a caller identity (page cookie, bearer token, or
`x-principal`) and only ever return that caller's trips. `TRIP_XRAY_GLOBAL=1` restores
the single-tenant all-trips dashboard for a private demo. The PIN, PROCL and
certificate-trust rules are written up in [`docs/security.md`](docs/security.md).

## What "committed" means here

This is a budget-accounting simulator. `committed` is money **allocated to a confirmed
booking in this system**, not money a real airline charged. Cancellation fees are money
forfeited; refunds are money returned to spendable budget. The certificate says exactly
that, so nobody has to overclaim:

> "Live bookings hold ₹26,500, cancellation fees cost ₹500, refunds returned ₹29,500,
> and ₹13,000 is unallocated."

## Protocol support

| Era | Entry point | Versions |
|---|---|---|
| Legacy handshake | `initialize` + `notifications/initialized` | 2024-11-05 → 2025-11-25 |
| Modern envelope | `server/discover` | 2026-07-28 |

Transport is Streamable HTTP on `/mcp` (`POST`, `GET`, `DELETE`, CORS + Private Network Access preflight): JSON
responses, or SSE when the client sends `Accept: text/event-stream`, full `mcp` 2.3.0 `ClientSession.discover()` (`2026-07-28`) compatibility, plus standard MCP
`prompts/*` and `resources/*` (`trip://firewall/invariants`, `trip://xray/snapshot`).

## Layout

```
app/
  config.py        TTLs, policy, capacity, auth, settlement mode
  money.py         integer paise parsing and Indian formatting
  errors.py        error taxonomy with speakable messages
  db.py            schema, serialised transactions, ledger verification
  ledger.py        balanced postings, bucket partition, reporting
  inventory.py     seeded providers + expiring quotes
  capacity.py      seats/rooms/slots, reserve/release/promote
  approvals.py     spoken-confirmation tokens bound to amount and target (+ optional EchoSeal)
  faults.py        opt-in provider faults for tests
  audit_persist.py durable rejected-action log (outside rollback)
  bookings.py      hold/confirm/cancel state machine, refunds, expiry sweep
  trips.py         trip aggregate, budget guard, temporal constraints, status
  saga.py          change-of-mind orchestration + Joint Disruption Salvage (`staged_plans`)
  recommend.py     deterministic ranking, HDSS sequencing, Pareto front, explanations
  trust_voice.py   GlassEar, PROCL, Causal Stress Replay, MMDS & EchoSeal verifier
  certificate.py   reconciliation payload + RSA-2048 signing
  xray.py          read-only judge audit snapshot for /xray
  xray_ui.py       self-contained offline HTML/JS for Judge Audit X-Ray
  voice_ui.py      self-contained zero-text /voice Live Aurora Orb HTML/JS
  voice_web.py     /voice session manager and Gemini TTS audio bridge
  tools.py         33 MCP tools, approval enforcement, ownership
  mcp.py           JSON-RPC 2.0, both protocol eras (`2024-11-05`..`2025-11-25` & `2026-07-28`)
  main.py          FastAPI app, auth, Origin/PNA checks, SSE, /xray, /voice, /mcp
agent/
  api.py           HttpApi (MCP) and InProcessApi
  brain.py         deterministic rule-based conversation policy
  llm_brain.py     optional Gemini / Groq / OpenRouter / OpenAI / Ollama LLM brain
  voice.py         Gemini Neural TTS/STT, Groq Whisper STT, Windows SAPI/pyttsx3, and text fallback
  host.py          the loop and CLI (--llm, --tts, --mic, --voice, --fast-tts, --trace)
demo/
  stage.py         one-command stage launcher (MCP + /xray + voice/LLM/chaos)
  chaos_demo.py    adversarial "Break My System" audit demo
  voice_finale.py  full-stack judge finale runner over HTTP
  finale_demo.py   in-process judge finale with exact rupee assertions
  voice_finale.txt scripted traveler utterances for the finale
  agent_system_prompt.md  system prompt for --llm mode
docs/
  operations.md    run it, configure it, check it, clean run
  developer.md     invariants, adding a tool, test map
  troubleshooting.md  symptoms, causes, fixes, deliberate limits
  security.md      PIN, PROCL, certificate trust, identity scoping, session binding
  NOVEL_NO_SCREEN_TECHNIQUES.md  design specification for voice-only techniques
scripts/
  check.py         suite + both demos in one command, one exit status
.env.example       sample environment variables for optional LLM and voice keys
requirements.txt   pinned Python dependencies
Dockerfile         container build with TRIP_PUBLIC_MCP=1 for cloud deployment
render.yaml        Render blueprint (free web service, /health check, TRIP_PUBLIC_MCP=1)
Procfile           process entrypoint for Railway / buildpack platforms
```

## Honest limits

- Providers are a **deterministic simulator**. Every search response says
  `"provider": "simulator"`; no live availability is claimed.
- The default agent is **rule-based** (`agent/brain.py`) for deterministic offline tests;
  pass `--llm` (with `GEMINI_API_KEY` / `GOOGLE_API_KEY`, `GROQ_API_KEY`,
  `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or local Ollama via `TRIP_LLM_PROVIDER=ollama`)
  for natural conversations in [`agent/llm_brain.py`](agent/llm_brain.py).
- Speech output (`--tts` or `/voice`) uses Gemini Neural TTS when `GEMINI_API_KEY` or
  `GOOGLE_API_KEY` is set, falling back per line to Windows SAPI (`pywin32`), `pyttsx3`
  on other platforms, or browser `speechSynthesis` in `/voice`. Listening (`--mic`) needs
  `SpeechRecognition` + `PyAudio` and uses Groq Whisper (`GROQ_API_KEY`), Gemini STT
  (`GEMINI_API_KEY`), or Google's free endpoint (`recognize_google`). Without audio
  packages it falls back to text, and a spoken run still prints its transcript. **No API
  key is required** to run the server, tests, or offline rule-based CLI.
- Group cost-splitting, multi-currency/FX, email delivery, and PDF receipts are not built.
- Signing keys are generated into `keys/` (git-ignored). Set `TRIP_KEY_PASSPHRASE` to
  encrypt the private key at rest; a production deployment belongs in a KMS, and the
  public key should be published out of band.
