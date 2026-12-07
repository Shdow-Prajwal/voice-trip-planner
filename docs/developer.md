# Developer notes

The short version: the **server** owns state, money and invariants; the **agent** only
chooses tool calls and speaks the strings it gets back.

## Layout

```
app/
  config.py        paths, TTLs, penalty policy, capacity, auth, settlement mode
  money.py         integer paise parsing and Indian formatting
  errors.py        error taxonomy with speakable messages
  db.py            schema, serialised transactions, whole-ledger verification
  ledger.py        balanced postings, bucket partition, reporting
  inventory.py     seeded providers + expiring quotes
  capacity.py      seats/rooms/slots: reserve, promote, release
  approvals.py     spoken-confirmation tokens bound to action/target/trip/amount (+ optional EchoSeal)
  faults.py        opt-in provider faults for tests
  audit_persist.py durable rejected-action log (written outside the rollback)
  bookings.py      hold/confirm/cancel state machine, refunds, expiry sweep
  trips.py         trip aggregate, budget guard, temporal constraints, status
  saga.py          change-of-mind orchestration + Joint Disruption Salvage (`staged_plans`)
  recommend.py     deterministic ranking, HDSS sequencing, Pareto front, explanations
  trust_voice.py   GlassEar, PROCL, Causal Stress Replay, MMDS & EchoSeal verifier
  certificate.py   reconciliation payload + RSA-2048 signing
  xray.py          read-only judge audit snapshot for `/xray`
  xray_ui.py       self-contained offline HTML/JS for Judge Audit X-Ray
  tools.py         33 MCP tools, schemas, approval enforcement, ownership
  mcp.py           JSON-RPC 2.0, `initialize` (`2024-11-05`..`2025-11-25`) + `2026-07-28` `server/discover`
  main.py          FastAPI app, auth, Origin/PNA checks, SSE, `/xray`
agent/
  api.py           HttpApi (MCP over HTTP) and InProcessApi
  brain.py         deterministic rule-based conversation policy
  llm_brain.py     optional Gemini / OpenRouter LLM tool-calling brain + schema sanitization
  voice.py         speech in/out with Gemini neural TTS/STT and text fallback
  host.py          the loop and CLI
```

## The three rules that everything else follows

1. **Money is `int` paise.** No float ever touches a balance. `rupees_to_paise`
   rejects `float` input and sub-paise precision instead of rounding, because silent
   rounding is how a ledger stops reconciling.
2. **Every entry balances.** `ledger.post` refuses moves that do not sum to zero, then
   re-checks the partition identity before returning.
3. **The buckets partition the budget:**

   ```
   budget_available + held + committed + refunds_pending + penalties_spent == initial_budget
   ```

   `opening_equity` is the contra account for the opening budget and is excluded from
   the partition. `refunds_settled` is derived from the `refunds` table, never posted,
   so a reporting counter cannot pollute the identity.

## Lifecycle of one rupee

```
OPENING      budget_available += B          opening_equity -= B
HOLD         budget_available -= a          held += a
COMMIT       held -= a                      committed += a
CANCEL(held) held -= a                      budget_available += a
CANCEL(conf) committed -= a                 penalties_spent += p, refunds_pending += (a - p)
SETTLE       refunds_pending -= r           budget_available += r
```

`headroom()` returns `budget_available` only. Pending refunds are deliberately **not**
spendable: an authorised refund is not cash until it settles.

Two figures, two meanings — do not conflate them:

- `remaining_budget` = spendable now (`budget_available`).
- `unallocated` = not yet spent (`budget_available + held + refunds_pending`).

Reconciliation is `spent + unallocated == initial_budget`. A single ambiguous
"remaining" number is how the pending-refund bug stayed hidden.

## Adding a tool

1. Write a handler `def _my_tool(conn, args) -> dict` in `app/tools.py`. It receives an
   open connection inside the caller's transaction; raise a subclass of `ToolError`
   for anything the traveler should hear.
2. If it mutates, wrap it in `_idempotent(...)` with a `request` dict that captures
   the arguments, so a retried voice turn replays instead of double-applying.
3. If it commits money, call `approvals.require(...)` **inside** the same transaction
   as the effect, with the amount resolved from a database row — never from the
   caller. A refused action rolls back, so the token is not burned and the traveler
   can retry.
4. Register it in `TOOLS` with a JSON Schema and a `mutating` flag. `tools/list` is
   generated from that dict, so the schema *is* the public contract.
5. Include a `spoken` string built from real numbers. The agent reads it verbatim.
6. Add a test in `tests/`. If it can move money, prove the ledger still verifies.

## Ordering rules that matter

- **Expiry sweep first.** Mutating handlers call `bookings.expire_holds` before reading
  state, so a stale hold cannot be confirmed.
- **Capacity inside the transaction.** `capacity.reserve` counts and inserts under the
  same `BEGIN IMMEDIATE` as the ledger post, so two holds cannot both see the last seat.
- **Saga plans before it cancels.** `saga.change` computes the affordable ceiling as
  `headroom + immediate_return` (where confirmed bookings return funds immediately only
  when `SETTLE_REFUNDS_IMMEDIATELY` is true) *before* touching the old booking. Otherwise
  a doomed swap would cancel a good booking and only then discover it cannot pay.
- **Joint Disruption Salvage stages before it runs.** `solve_disruption_salvage` searches
  Tiers 0–3 (`zero_sacrifice`, `drop_colliding_activity`, `drop_activity_for_budget`,
  `downgrade_hotel`) under the 5-bucket liquidity invariant and writes a canonical
  SHA-256-hashed plan to `staged_plans`. `execute_salvage_plan` verifies target rows and
  replacement capacity *before* cancelling anything, consumes the `execute_salvage`
  approval token and staged plan atomically, and rolls back cleanly on any fault.
- **Approval gate validates PIN and EchoSeal before consuming the token.**
  `approvals.require` checks action, target, trip, amount, expiry, `voice_pin`, and
  opt-in `EchoSeal` (`spoken_echo` via `trust_voice.verify_spoken_echo`, guarding against
  `EchoRequired`, twin-digit `AcousticMismatch`, city homophones, and `ParrotEcho`) before
  marking `consumed_at`, so refused retries never burn a token.
- **Refusals are logged outside the rollback.** `audit_persist.record` appends to JSONL
  with recursive `voice_pin`/`pin` redaction and `fsync`; a row in a rolled-back
  transaction would vanish.

## Voice-safety & MCP `2026-07-28` layers (`trust_voice.py` & `mcp.py`)

- **GlassEar (`app/trust_voice.py`)**:
  - `voice_seal(chain_head_sha256)` derives a deterministic `Word-NN` checksum from the
    SHA-256 ledger hash chain head, surfaced on mutations, reads, certificates, and `/xray/state`.
  - `canonical_equation(money)` emits the exact partition identity omitting zero middle terms.
  - `scan_traps` (`TrapRadar`) + `format_risk_first` front-load up to two `Warning:` clauses
    across 6 trap classes (`ITINERARY_COLLISION`, `TIGHT_BUFFER` `<90m` warning-only,
    `PENALTY_TRAP`, `REFUND_LOCKUP`, `PREFERENCE_DRIFT`, `SILENT_DEFAULT`, `EXPIRY_CLIFF`).
  - `verify_spoken_claim` audits spoken spent, spendable remaining (catching unallocated vs
    held/pending-refund traps), destination, fee-free claims, and `VoiceSeal` against SQLite.
- **Opt-In EchoSeal (`app/trust_voice.py` & `app/approvals.py`)**:
  - Default trips leave `requires_echo=False`; opt in via `request_approval(..., require_echo=True)`,
    `preferences.echo_seal=True`, or `TRIP_ECHO_SEAL=1`.
  - `request_approval` includes phonetic disambiguations (twin-digit pairs like `one-five thousand`,
    confusable cities like `Goa, West Coast (G-O-I)` vs `Guwahati`, and `6-Echo-` for `6E` codes).
- **MCP `2026-07-28` discovery & strict JSON-RPC (`app/mcp.py`)**:
  - `server/discover`, `prompts/*`, `resources/*`, `tools/list`, and `tools/call` include
    the wire fields required by `mcp` 2.3.0 `ClientSession.discover()` (`resultType`,
    `cacheScope`, `ttlMs`, `_meta["io.modelcontextprotocol/serverInfo"]`).
  - `ToolError` replies include `Hint:` and key `details` in `content[0].text`, and
    non-dict `params`/`arguments` (including falsy `[]`, `""`, `False`, `0`) are rejected strictly.

## Why the brain is not an LLM

`agent/brain.py` is a policy, not a transcript: it parses the utterance, then chooses
tools from the results it just received (nearest departure hour, cheapest alternative
excluding the current booking, best title match). Every number it says came from a
tool payload. That makes the demo reproducible and makes "the model invented a price"
structurally impossible. An LLM host can be swapped in behind `agent/api.py` without
touching the ledger, approval gate or invariants.

## Test map

| File | Proves |
|---|---|
| `test_ledger` | postings balance; a broken entry is refused; tamper detection; INR grouping |
| `test_lifecycle` | budget refusal with exact shortfall, idempotent retry, hold expiry, illegal transitions |
| `test_approval` | tokens are action-, trip-, target-, amount- and time-bound, single use |
| `test_capacity` | capacity accounting, and two threads racing for the last seat |
| `test_refunds` | pending refunds are not spendable; settlement happens once |
| `test_saga_failures` | injected faults leave the original booking intact and are audited |
| `test_temporal` | flight vs hotel checkout, trip window, consistent itineraries |
| `test_auth` | bearer tokens, trip ownership, Origin allow-list |
| `test_idempotency` | key reuse with different arguments is refused; retention sweep |
| `test_property` | 20 randomized action sequences keep the partition exact after every step |
| `test_agent` | the spoken script drives real tool calls and reaches the pinned figures |
| `test_voice` | speech falls back to text; the host loop and CLI behave |
| `test_server` | handshake, `server/discover`, `tools/list`, `isError`, auth |
| `test_xray` | live Judge Audit X-Ray snapshot, transcript feed, SSE stream, Origin/disable guards |
| `test_llm_brain` | Gemini + OpenRouter tool-calling loops, schema sanitization, approval & error paths |
| `test_inventory_expanded` | expanded city network, dynamic deterministic flights/hotels/activities, DEL→BLR refusal |
| `test_disruption_and_pin` | spoken Voice PIN enforcement, live disruption detection, atomic recovery saga |
| `test_recommend` | deterministic flight comparison phrasing |
| `test_mcp_interop` | the official `mcp` 2.3.0 SDK client, over real HTTP |
| `test_public_mcp` | open `TRIP_PUBLIC_MCP=1` mode: no auth, CORS/PNA, `GET`/`DELETE /mcp`, stateless search, opt-in `reset_demo_data`, `mcp` 2.3.0 `2026-07-28` `discover()` |
| `test_security_hardening` | forged browser headers cannot waive voice auth; signed UI cookies; session ownership; authenticated `/xray` state; 413 body cap; PIN brute-force lockout; public wipe gate |
| `test_judge_experience` | JSON floats, parameter aliases, `recommend_trip_packages`, `update_budget`, dry-run preview, hash chains, concurrent stress, full fuzz invariants |
| `test_root_cause_fixes` | Wave 1 & 2 audit regressions: per-trip `verify_ledger`, read-only `xray.snapshot`, ownership/`trip_id` & `budget_paise` guards, legacy DB migration, zero-paise refunds, certificate statements & key regen, deferred-refund swap ceiling, MCP strictness/`ToolError.hint`/PNA/origins, PIN redaction, money/inventory/recommend edges, Brain & LLMBrain rollback/schemas |
| `test_glass_ear_salvage_echo` | GlassEar (`VoiceSeal`, `canonical_equation`, `TrapRadar`, `verify_spoken_claim`), Joint Disruption Salvage (Tiers 1–3, simulated fault rollback, deferred-refund liquidity refusal), and Opt-In EchoSeal (`require_echo`, `preferences.echo_seal`, `TRIP_ECHO_SEAL=1`, twin-digit/homophone/parrot rejections, `6-Echo-`) |

Run one file while working:

```bash
.venv/Scripts/python.exe -m pytest tests/test_ledger.py -q
```

`tests/conftest.py` gives every test its own database, key directory, data directory
and cleared fault queues. Do not share module-level state between tests; the fixtures
exist because that sharing caused real bugs during the build.
