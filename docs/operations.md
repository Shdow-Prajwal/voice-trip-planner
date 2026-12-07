# Operations

How to run, configure and check this server. Everything here is derived from
`app/config.py`, `app/main.py` and the demo scripts; if a value disagrees with the
code, the code is right.

## Start the server

```bash
cd Desktop/voice-trip-planner
.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

On Linux/macOS use `.venv/bin/python`. The app is headless: there is no UI, and
`GET /` only returns a pointer to `/mcp`.

## Endpoints

| Path | Method | Auth | Purpose |
|---|---|---|---|
| `/` | GET | none | Judge Welcome Portal HTML (in browser) or JSON index pointing to `/mcp` |
| `/health` | GET | none | Liveness plus ledger check, tool count (`33`), protocol versions |
| `/tools` | GET | bearer (or none if `TRIP_PUBLIC_MCP=1`) | Flat list of the 33 tools |
| `/mcp` | GET, POST, DELETE | bearer (or none if `TRIP_PUBLIC_MCP=1`) | Streamable HTTP / JSON-RPC 2.0: `initialize`, `server/discover` (`2026-07-28`), `ping`, `prompts/*`, `resources/*`, `tools/list`, `tools/call`, batches, `GET` stream/info, `DELETE` session, PNA `OPTIONS` |
| `/certificate/verify` | POST | none | Verify a signed certificate without speaking |
| `/money/{trip_id}` | GET | bearer | Money summary for one trip (owner only) |
| `/xray` | GET | none (Origin-checked; `?token=` mints a UI cookie) | Read-only Judge Audit X-Ray HTML dashboard (`VoiceSeal`, `TrapRadar`, `EchoSeal` tags) |
| `/xray/state` | GET | bearer or signed UI cookie (none if `TRIP_PUBLIC_MCP=1`) | JSON audit snapshot for `/xray` |
| `/xray/stream` | GET | bearer or signed UI cookie (none if `TRIP_PUBLIC_MCP=1`) | SSE live updates for `/xray` |
| `/xray/transcript` | POST | bearer | Append a live voice turn (`Traveler`/`Agent`) to `/xray` |
| `/voice` | GET | none (Origin-checked; `?token=` mints a UI cookie) | Screenless orb page |
| `/voice/session`, `/voice/turn`, `/voice/tts` | POST | bearer or signed UI cookie (none if `TRIP_PUBLIC_MCP=1`) | Live voice session, turn, and TTS bridge |

`/health` and `/certificate/verify` are public on purpose: one is a probe, the other
is how a judge checks a receipt independently.

## Environment variables

All are read once at import time by `app/config.py`.

| Variable | Default | Meaning |
|---|---|---|
| `TRIP_DB` | `data/trip.db` | SQLite file. Point it at a temp path for a throwaway run. |
| `TRIP_DATA_DIR` | `data/` | Where certificates and the rejected-action log are written. |
| `TRIP_KEYS_DIR` | `keys/` | Where the RSA key pair is generated on first use. |
| `TRIP_API_TOKENS` | generated | Comma-separated `token:user_id` pairs. When unset and auth is on, a random token is generated per process and printed to stderr. |
| `TRIP_ALLOW_DEV_TOKEN` | `0` | `1` opts into the fixed `dev-token:traveler` convenience token when `TRIP_API_TOKENS` is unset. Never enable it on a shared server. |
| `TRIP_AUTH_REQUIRED` | `1` | Set `0` to trust the caller (used by the interop test). Never do this in a shared environment unless `TRIP_PUBLIC_MCP=1` is intended. |
| `TRIP_PUBLIC_MCP` | `0` | Set `1` for public cloud/judge MCP hosting: disables auth (`401`), enables CORS (`*` + `Mcp-Session-Id`), allows external origins, and raises default item capacity to `50` per day. |
| `TRIP_XRAY_ENABLED` | `1` | Set `0` to disable `/xray`, `/xray/state`, and `/xray/stream`. |
| `TRIP_ALLOW_DEMO_RESET` | `0` | `1` enables the destructive `reset_demo_data` tool. Leave off on public deployments so no anonymous caller can wipe the database. |
| `TRIP_MAX_BODY_BYTES` | `1000000` | Request body cap; larger requests get `413` before parsing. |
| `APPROVAL_MAX_FAILURES` | `5` | Failed PIN/EchoSeal attempts per trip before money actions are locked. |
| `APPROVAL_LOCKOUT_SECONDS` | `300` | Lockout window after too many failed confirmation attempts. |
| `APPROVAL_MAX_REQUESTS` | `60` | Approval-token requests allowed per trip per window. |
| `APPROVAL_REQUEST_WINDOW_SECONDS` | `60` | Window for `APPROVAL_MAX_REQUESTS`. |
| `TRIP_UI_COOKIE_TTL_SECONDS` | `28800` | Lifetime of the signed HttpOnly cookie minted by `/voice?token=` and `/xray?token=`. |
| `TRIP_UI_SECRET` | random per process | Shared secret for signing UI cookies. Set it when running multiple uvicorn workers so any worker can verify a cookie minted by another. |
| `TRIP_KEY_PASSPHRASE` | unset | Encrypts the RSA private key at rest with PKCS#8 best-available encryption. An existing unencrypted key is re-wrapped on next use. |
| `TRIP_ALLOWED_ORIGINS` | localhost set | Extra exact browser origins, or `*` to allow any origin. `localhost`/`127.0.0.1` hosts are always allowed. |
| `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | unset | Enables `--llm` conversational mode in `agent.host` / `demo/stage.py`. |
| `TRIP_LLM_PROVIDER` / `TRIP_LLM_MODEL` | `auto` / flash | Override LLM provider (`gemini`, `openrouter`, `openai`) or model slug. |
| `TRIP_TTS_RATE` | unset | Optional Windows SAPI speech rate (`-10` to `10`). |
| `TRIP_TTS_VOICE` | `Kore` | Gemini Neural TTS voice name when `GEMINI_API_KEY` is set. |
| `TRIP_NEURAL_TTS` | `1` | Set `0` to force offline Windows SAPI / `pyttsx3` instead of Gemini TTS. |
| `TRIP_STT_MODE` | `auto` | `auto`, `gemini`, or `google` speech-to-text mode for `--mic`. |
| `HOLD_TTL_SECONDS` | `300` | How long a held booking stays reserved before funds auto-release. |
| `QUOTE_TTL_SECONDS` | `900` | How long a quoted price is honoured. A hold must present a live quote. |
| `APPROVAL_TTL_SECONDS` | `180` | How long a spoken "yes" stays usable. |
| `IDEMPOTENCY_RETENTION_HOURS` | `24` | How long stored idempotency responses are kept for replay. |
| `SETTLE_REFUNDS_IMMEDIATELY` | `1` | `0` keeps refunds in `refunds_pending` until `settle_refund` is called. |
| `TRIP_ECHO_SEAL` | `0` | `1` enables mandatory `EchoSeal` spoken readback verification (`spoken_echo`) across all approval-gated actions. Trips can also opt in via `preferences.echo_seal=true` or `request_approval(..., require_echo=true)`. |
| `CAPACITY_FLIGHT` / `CAPACITY_HOTEL` / `CAPACITY_ACTIVITY` | `6` / `3` / `4` | Simulated units per item per service date. Capacity is global across trips. |

Files written at runtime:

| Path | Written by | Committed? |
|---|---|---|
| `data/trip.db` (+ `-wal`, `-shm`) | every tool call | no, `data/` is git-ignored |
| `data/rejected_actions.jsonl` | `app/audit_persist.py` on any refused tool | no |
| `data/certificates/*.json` | `export_certificate` | no |
| `keys/private_key.pem`, `keys/public_key.pem` | first `issue_certificate` | no, `*.pem` is git-ignored |

The signing key is generated on first use. Set `TRIP_KEY_PASSPHRASE` to encrypt it at
rest for a deployment; a real production key still belongs in a KMS, with the public
key published out of band. The private key file is chmod `600` where the OS supports it.

## Checks before a demo

```bash
# everything at once: the suite plus both demos, one exit status
.venv/Scripts/python.exe scripts/check.py

# 1. the suite
.venv/Scripts/python.exe -m pytest -q

# 2. the server is up and its ledger verifies
curl -s http://127.0.0.1:8000/health
# {"status":"ok",...,"ledger_ok":true,"auth_required":true,...}

# 3. auth is actually on
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/mcp \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
# 401
```

Then run one of the demos (below). A demo exiting non-zero means a rupee figure
drifted, not that the process was flaky.

## Demo commands

```bash
# full stack: starts uvicorn on a free port, temp DB, agent over HTTP, then
# reads /money and verifies the certificate through the server
.venv/Scripts/python.exe demo/voice_finale.py

# same conversation in-process; asserts every figure
.venv/Scripts/python.exe demo/finale_demo.py

# interactive against an already-running server
.venv/Scripts/python.exe -m agent.host

# speak and listen: Windows uses the built-in SAPI voice, other platforms need
# pyttsx3; listening needs SpeechRecognition + PyAudio and a network (Google STT)
.venv/Scripts/python.exe -m agent.host --tts --mic

# install the optional speech packages
.venv/Scripts/python.exe -m pip install pyttsx3 SpeechRecognition PyAudio
```

A spoken run prints the same transcript it speaks, so `--tts` still leaves a log. It is
much slower than text: `demo/voice_finale.py` reads 420 words of replies aloud, which
took about 5m40s on the reference machine at the default voice rate, versus 29s typed.
If the microphone cannot be opened, cannot hear anything, or recognition fails, the
agent says so on stderr and falls back to typing for that line.

Both demos create a throwaway database, data directory and key directory per run, so a
rehearsal never touches `data/trip.db` and never consumes inventory capacity the real
demo needs. Capacity is global and cumulative per item per service date, which is why
that matters: three rehearsals against one database would sell out the demo's own hotel.

## Clean run

`data/` and `keys/` are generated. To rehearse from scratch without losing an
existing database, prefer a temp DB rather than deleting:

```bash
TRIP_DB=/tmp/rehearsal.db .venv/Scripts/python.exe demo/voice_finale.py
```

If you do want a truly empty project (no demo state, no old certificates):

```bash
rm -rf data keys
```

Both are git-ignored, so nothing tracked is lost. The next run recreates the
schema, a fresh RSA key pair and empty logs.

## Inspecting state

```bash
# money for one trip, with the partition identity checked
curl -s http://127.0.0.1:8000/money/<trip_id> -H 'Authorization: Bearer dev-token'

# the journal plus verification, over MCP
curl -s -X POST http://127.0.0.1:8000/mcp -H 'Authorization: Bearer dev-token' \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_ledger","arguments":{"trip_id":"<trip_id>"}}}'

# durable refusals, newest last
tail -5 data/rejected_actions.jsonl
```

`/health` reports `ledger_ok` across every trip in the database, so a red flag there
means some trip's buckets no longer sum to its budget.

## Verifying a certificate without trusting the server

`POST /certificate/verify` accepts `{"payload": ..., "signature_b64": ...}` and
optionally `public_key_pem`. Omit the key to use the server's own public key; pass
it to verify against a key you obtained elsewhere. Editing one rupee in the payload
returns `{"valid": false}`.

## Public Cloud Hosting (SEED Hackathon Mode)

For public MCP judge testing without local tunnels or tokens, deploy with `TRIP_PUBLIC_MCP=1`:

- **Auth-free & browser-safe**: `TRIP_PUBLIC_MCP=1` disables bearer auth (`401`), enables permissive CORS (`Access-Control-Allow-Origin: *`, `OPTIONS` preflight with `Access-Control-Allow-Private-Network: true`, `Mcp-Session-Id` exposed), supports `GET /mcp` and `DELETE /mcp` alongside `POST /mcp` (including `2026-07-28` `server/discover` wire metadata), enables stateless `search_*` calls without `trip_id`, defaults omitted `create_trip` `end_date`/`budget_rupees`, exposes `reset_demo_data` only when `TRIP_ALLOW_DEMO_RESET=1`, and raises default daily capacity to `50`.
- **Render Blueprint (`render.yaml`)**: Python web service (`plan: free`), runs `uvicorn app.main:app --host 0.0.0.0 --port $PORT`, health-checks `/health`, sets `TRIP_PUBLIC_MCP=1`, and stores SQLite/keys under `/tmp/voice-trip-data` and `/tmp/voice-trip-keys`.
- **Docker (`Dockerfile`)**: Builds on `python:3.11-slim`, sets `TRIP_PUBLIC_MCP=1`, exposes port `8000`, and starts `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}`.
- **Procfile (`Procfile`)**: `web: TRIP_PUBLIC_MCP=${TRIP_PUBLIC_MCP:-1} uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}` for Heroku/Railway/Railpack runtimes.

### Verifying a public deployment

1. Open `https://<your-host>/health` and confirm `"public_mcp": true`, `"auth_required": false`, `"tools": 33`, and `"ledger_ok": true`.
2. Connect with MCP Inspector (`npx @modelcontextprotocol/inspector`) using Streamable HTTP URL `https://<your-host>/mcp` and no Authorization headers.
3. Confirm `tools/list` returns all 33 tools (including `verify_spoken_claim`, `sync_mental_model`, `solve_disruption_salvage`, `execute_salvage_plan`), run a stateless `recommend_trip_packages` or `create_trip`, open `/xray?token=dev-token` to watch `VoiceSeal`, `GlassEar TrapRadar`, and the Live MCP Wire Feed, and invoke `reset_demo_data` between tests with `TRIP_ALLOW_DEMO_RESET=1`.
