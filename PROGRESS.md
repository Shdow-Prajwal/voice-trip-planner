# PROGRESS LOG — Voice Trip Planner

Append-only build log. Every phase, every error, every decision gets an entry.
Newest entries at the bottom. Times are local (IST), dates 2026-11-17.

Format:

```
## [phase] title
- did: ...
- result: ...
- problem: ...   (only when something broke)
- fix: ...       (only when something broke)
- decision: ...
```

---

## [0] Kick-off

- **did:** Read `Downloads/deep-research-report.md` (the PRD). Checked the workspace for an
  existing travel/MCP project to extend — none exists (`argus-car`, `rea`, `saas`-era docs
  are unrelated). Found `Downloads/deep-research-report.md` only.
- **result:** No prior code, so this is a greenfield build.
- **decision:** Project lives at `Desktop/voice-trip-planner/` per the user's instruction.
  Python 3.11.9 is on PATH; no `fastapi` globally, so a project-local `.venv` is used.
- **did:** Wrote `IMPLEMENTATION_PLAN.md` with 11 phases, 10 acceptance criteria, and six
  documented deviations from the PRD.
- **result:** Plan committed to disk before any code, so the build can be audited against it.

## [1] Dependency install

- **did:** `python -m venv .venv` then pinned installs: fastapi 0.115.6, uvicorn 0.34.0,
  pydantic 2.10.4, cryptography 44.0.0, pytest 8.3.4, httpx 0.28.1. Ran in the background
  while writing the foundation files.
- **problem:** First check (`python -c "import fastapi"`) failed with `ModuleNotFoundError`,
  but that was the *system* interpreter, not the venv.
- **fix:** Re-checked with `.venv/Scripts/python.exe -m pip list`. All five packages present.
  No action needed; the earlier check was simply the wrong interpreter.

## [2] Money + errors + config

- **did:** `money.py` (int paise, rupee parsing, Indian digit grouping `₹12,34,567.89`,
  `split_amount`), `errors.py` (12 speakable error classes with codes), `config.py`
  (hold TTL 300 s, quote TTL 900 s, cancellation policy in basis points + flat fees).
- **decision:** `rupees_to_paise` **rejects** sub-paise precision and any `float` input
  instead of rounding. Silent rounding is how a ledger stops reconciling.
- **decision:** Cancellation fees are basis points + flat paise, capped at the price, so the
  money path never needs a fraction. Hotels: flat ₹500 (matches the PRD's script). Flights
  and activities: free.

## [3] Schema + ledger

- **did:** Wrote `db.py` (10 tables, WAL, `BEGIN IMMEDIATE` serialised writes,
  thread-local connections, re-entrant transaction context manager) and `ledger.py`.
- **decision (plan D1):** the PRD's postings are not double-entry (`debit HeldFunds, credit
  Committed`; `debit Budget, credit Penalties`). Replaced them with signed posting pairs
  that sum to zero over buckets, plus the partition identity
  `available + held + committed + refunds_pending + penalties == initial_budget`.
- **problem:** First draft put `refunds_settled` in the bucket list *and* posted to it during
  `SETTLE_REFUND`. That entry would sum to `+refund`, not zero, so the ledger would have
  refused every refund — or worse, silently unbalanced if the check were relaxed.
- **fix:** `refunds_settled` is no longer a bucket. It is derived with
  `SUM(refunds.amount_paise) WHERE status='settled'`. Posting buckets are now
  `available, held, committed, refunds_pending, penalties, opening_equity`, of which the
  first five are the partition.
- **problem:** The opening budget had no balanced counter-entry, so stored balances could not
  be reconciled against raw postings.
- **fix:** `create_trip` posts `budget_available += B` against a new `opening_equity` contra
  bucket (`-= B`). `opening_equity` is excluded from the partition, so the identity still reads
  `partition == budget`, and `verify_ledger` can compare postings to materialised balances
  for every bucket including equity.

## [4] Providers + quotes

- **did:** `inventory.py`: 11 flights over 3 routes, 8 hotels over 3 cities, 7 activities.
  Prices match the PRD's demo figures exactly (DG101 ₹12,000, SG202 ₹11,500, XT303 ₹13,000,
  Sunshine ₹5,000/night, OceanView ₹4,500/night, SeaView ₹9,000/night, SunStay ₹6,000/night,
  city tour ₹3,000) so the transcript and the database agree line for line.
- **decision (plan D4):** no price drift. Searches issue `quote_id`s with a TTL, and a hold
  must present one. The committed price is always the price the judge heard. Quotes are
  reusable until expiry (a judge may re-pick an option) but the price is frozen.
- **decision:** unknown cities fail with a `known_cities` list rather than an empty result, so
  the agent can say something useful instead of "no flights".

## [5] Booking lifecycle

- **did:** `bookings.py`: transition table (`held → confirmed|cancelled|expired`,
  `confirmed → cancelled`, terminal states closed), lazy expiry sweep on every tool call,
  hold/confirm/cancel/book_activity, penalty split, refund row + settlement.
- **problem:** Confirming a booking whose hold had just been swept raised the generic
  `InvalidState("cannot move expired to confirmed")` instead of a `HoldExpired`.
- **fix:** `confirm()` special-cases `status == "expired"` first and raises `HoldExpired` with
  the expiry timestamp, so the agent can say "that hold expired, shall I re-hold it".
- **decision:** activities bypass the hold step (`available → committed` in one entry), since a
  ₹3,000 tour does not need a five-minute reservation window.

## [6] Budget, constraints, saga

- **did:** `trips.py` (aggregate, `budget_guard` with exact shortfall, `assert_bookable` for
  same-kind overlap and land-before-checkout) and `saga.py` (plan → release → rebook, with a
  compensation that re-holds the previous item if the new one fails).
- **decision:** the saga's affordability check runs **before** anything is cancelled, using
  `headroom + old_price - penalty` as the ceiling. Otherwise a doomed swap would cancel a good
  booking first and only then discover it cannot afford the replacement.
- **problem:** a "plan rejected" row written to `saga_log` before raising is destroyed by the
  transaction rollback that the raise itself triggers — the log claimed to record something it
  never stored.
- **fix:** removed the rejected-plan log. `saga_log` now only contains sagas that actually ran.
  The refusal carries the plan in the error's `details` instead
  (`old_price_paise`, `new_price_paise`, `penalty_paise`, `affordable_ceiling_paise`).

## [7] Recommendations

- **did:** `recommend.py`: deterministic weighted scoring (`cheapest` / `fastest` / `morning` /
  `balanced`), Pareto front over (price, duration) and (price, rating), and explanation text
  assembled from the actual difference between the top two options.
- **decision:** the LLM never writes a reason. `explanation` is generated in Python from
  numbers in the candidate set, so it cannot hallucinate a justification.
- **note:** floats are used for *scores only*. No money value is ever a float; the A10 check
  in Phase 10 looks at the money path specifically.

## [8] MCP surface + HTTP

- **did:** `tools.py` (21 tools with JSON Schemas, idempotency wrapper writing the stored
  response inside the same transaction as the mutation), `mcp.py` (JSON-RPC 2.0:
  `initialize`, `tools/list`, `tools/call`, `ping`, batch), `main.py` (FastAPI: `/mcp`,
  `/health`, `/tools`, `/certificate/verify`, `/money/{trip_id}`).
- **decision:** tool failures return `isError: true` with a speakable message; JSON-RPC errors
  are reserved for protocol problems (unknown method, missing params, parse error).
- **decision:** the internal-exception branch returns the exception *message*, not a stack
  trace, so nothing internal can leak into a spoken turn.

## [9] Certificate

- **did:** `certificate.py`: payload built purely from rows (trip, money, ledger check,
  line items, journal, saga log), canonical JSON (`sort_keys`, no whitespace), SHA-256 digest,
  RSA-2048 PKCS#1 v1.5 signature, keys generated on first use.
- **problem:** `PRIVATE_KEY_PATH` / `PUBLIC_KEY_PATH` were module-level constants computed from
  `config.KEYS_DIR` at import time. Monkeypatching the config in tests silently kept writing
  the real key directory, so tests would share state.
- **fix:** both paths are now functions resolved per call. Tests redirect `config.KEYS_DIR`
  into `tmp_path`.
- **decision:** the payload is signed twice during issue — once to validate, once after the
  `certificate_id` is added — so the id itself is inside the signed body and cannot be swapped.

## [10] Tests

- **did:** `tests/conftest.py` (per-test DB and key dir), `test_ledger.py` (7 tests),
  `test_lifecycle.py` (7 tests), `test_finale.py` (2 tests).
- **covered:** unbalanced entry refused; hold/commit/cancel returns funds; hotel fee split;
  tampered posting detected; Indian money formatting; over-budget refusal with exact shortfall;
  idempotent double hold charges once; second active flight conflicts; expired hold releases
  funds and refuses confirmation; double confirm and double cancel rejected; expired quote
  refused; unknown tool rejected; the full finale with pinned figures; an unaffordable swap
  refused with nothing moved.

## [11] First test run

- **did:** `.venv/Scripts/python.exe -m pytest -q`.
- **result:** 14 passed, 1 failed, 2.27 s.
- **problem:** `test_money_formatting_is_indian_grouped` asserted
  `format_inr(123_456_789) == "₹1,23,456,789.00"`. The code returned `₹12,34,567.89`.
- **fix:** the **test** was wrong. 123,456,789 paise is ₹12,34,567.89, and the code was
  correct. Corrected the assertion and added a crore-scale case
  (`1_234_567_890` paise → `₹1,23,45,678.90`) so the grouping loop above seven digits is
  actually exercised instead of being asserted only by one three-digit case.
- **result after fix:** 15 passed.

## [12] Demo replay

- **problem:** `UnicodeEncodeError: 'charmap' codec can't encode character '\u2192'` on the
  first print. The Windows console defaults to cp1252, so `→` and `₹` both crash `print`.
- **fix:** reconfigure `sys.stdout` and `sys.stderr` to UTF-8 with `errors="replace"` at the
  top of `demo/finale_demo.py`, before any output. Text unchanged; only the stream encoding.
- **result:** demo exits 0 with all 9 checks OK. Journal shows 16 balanced entries and the
  certificate signature verifies, while a single edited rupee is rejected.
- **observed output (abridged):**

```
  initial budget      ₹40,000.00
  live bookings       ₹26,500.00
  cancellation fees   ₹500.00
  refunds returned    ₹29,500.00
  unallocated         ₹13,000.00
  spent               ₹27,000.00
  spent + unallocated ₹40,000.00
  verification: PASSED
  OK signature valid: True
  OK tampered certificate rejected: False
  RESULT: all checks passed. Every rupee reconciles.
```

- **note (plan D2 confirmed in practice):** the journal proves why the PRD's own arithmetic
  was wrong. `CANCEL_CONFIRMED committed-₹15,000 penalties_spent+₹500 refunds_pending+₹14,500`
  is a three-way split; the PRD's line "total spent ₹26,500, ₹13,500 returned" drops the ₹500
  fee. This build reports spent ₹27,000, unallocated ₹13,000, which is the same trip with the
  fee accounted for.

## [13] Server smoke test

- **did:** boot `uvicorn app.main:app`, then `curl` `/health`, `initialize`, `tools/list`,
  `tools/call create_trip`, and a deliberate failing `tools/call`.
- **problem:** first attempt printed
  `./.venv/Scripts/python.exe: No such file or directory` for the two piped checks. Cause:
  `cd "dir" && uvicorn ... &` backgrounds the **whole** `cd && …` list, so the `cd` only took
  effect inside the background subshell and the foreground shell was still in the home
  directory. Not a code defect — `health` and `initialize` had already answered correctly.
- **fix:** `cd` as its own statement, then background the server. Re-ran.
- **result:**

```
--- health ---     {"status":"ok","version":"0.1.0","provider":"simulator","currency":"INR","tools":21,"ledger_ok":true}
--- tools count --- 21 tools
--- create_trip --- isError=False | trip=trip_1a78a685e3e54a68 | remaining=₹40,000.00
--- error path ---  isError=True | code=NotFound
```

- **decision:** tool failures come back as `isError: true` with a `code`, never as a
  transport error, so the voice agent can speak them instead of crashing its turn.

## [14] Acceptance audit (plan section 6)

| # | Criterion | Evidence | Result |
|---|---|---|---|
| A1 | No tool call can create money | `ledger.post` raises `LedgerError` unless moves sum to zero; `test_unbalanced_entry_is_refused` | PASS |
| A2 | Every booking change is a legal transition | `TRANSITIONS` table; `test_cannot_confirm_twice_or_cancel_cancelled` | PASS |
| A3 | Over-budget selection refused with the shortfall | `OverBudget.details.shortfall_paise == 700_000` (Rs 12,000 flight vs Rs 5,000 budget) | PASS |
| A4 | Repeating an idempotency key charges once | `test_duplicate_hold_with_same_key_charges_once`: 1 `HOLD` entry, `held == 1_200_000` | PASS |
| A5 | Expired hold returns funds automatically | `test_expired_hold_releases_funds`: `held == 0`, budget back to Rs 40,000, confirm raises `HoldExpired` | PASS |
| A6 | Cancel-with-penalty splits correctly | Rs 15,000 hotel → refund Rs 14,500 + fee Rs 500, `penalties_spent == 50_000` | PASS |
| A7 | Finale replay reconciles exactly | `test_finale_replay` pins committed/penalty/spent/refunds/remaining | PASS |
| A8 | Certificate verifies, and fails when edited | `test_finale_replay`: `valid == True`, then `remaining + 100` → `valid == False` | PASS |
| A9 | `tools/list` and `tools/call` over JSON-RPC | `tests/test_server.py` (4 tests, in-process) plus live `curl` on a real uvicorn boot | PASS |
| A10 | Zero floats in the money path | `grep` over `app/`: `Decimal` appears only in `money.py` (parse boundary `int(scaled)`, plus the display-only `paise_to_rupees`); floats appear only in `recommend.py` scoring; all `*_paise` columns are `INTEGER` | PASS (with the caveat below) |

- **caveat on A10:** `money.py` uses `Decimal` to *parse* a rupee string exactly (`"40000.50"`)
  and then returns `int` paise; `paise_to_rupees` returns a `Decimal` for display only and is not
  called on any arithmetic path. So: no float ever touches a balance, and no balance is stored as
  anything but an integer. The claim is "integer paise end to end", not "no Decimal object exists".

## [15] Deliberately not built

Per the PRD's own priority tags (3) and plan D6: group cost-splitting, multi-currency/FX locking,
real email delivery, live provider APIs, and a real-time visual log. The certificate's "email" step
writes the signed file to `data/certificates/` and says so out loud.

## [16] Final state

- 19 tests pass (`pytest -q`, 2.4 s).
- Demo exits 0 with every rupee check green.
- Server boots, lists 21 tools, and answers `tools/call` with correct `isError` semantics.
- Plan deviations D1–D6 were all forced by the PRD's own inconsistencies (ledger postings that are
  not double-entry, demo arithmetic that drops a fee) rather than by convenience.

## [17] Where I would go next

1. Persist the `saga_log` of a *rejected* plan somewhere outside the rolled-back transaction, so
   refusals are auditable too (currently they live only in the error payload).
2. Add a property-based test over random booking sequences asserting the partition identity holds
   after every step, instead of the fixed finale.
3. Replace the flat JSON-RPC log of idempotent responses with a TTL, so the table cannot grow
   forever across many trips.
4. Add an SSE transport if the chosen voice client cannot POST JSON-RPC.

---

# Phase 2 — review response (voice layer, approval, capacity, interop)

## [18] Review intake and what was prioritised

An external review graded the build: strong financial core, but not yet a voice
application, and several correctness paths untested. Its priority order was accepted:

1. a real agent loop using MCP tools (not a replay script),
2. MCP interoperability verified with an independent client,
3. spoken approval before money moves,
4. financial tests (async refunds, duplicates, random sequences),
5. capacity + concurrency,
6. failure recovery,
7. endpoint security and audit,
8. cleanup of the small gaps.

Live provider APIs, multi-currency, group splitting, email and PDF were left out on
purpose: none of them makes the demo more trustworthy.

## [19] Approval gate (`app/approvals.py`, migration-free new table)

- **what:** every money-committing tool (`confirm_*`, `cancel_*`, `change_*`,
  `book_activity`) now requires `approval_token`.
- **how:** `request_approval(trip_id, action, target_id)` resolves the amount **from the
  database** (booking price, or quote price), not from the caller, and returns a token
  plus the sentence to read aloud. `approvals.require()` checks action, target, trip,
  amount and expiry, then consumes the token **inside the same transaction as the
  action**.
- **why that ordering:** a refused action rolls back, so the token is not burned and the
  traveler can retry without hearing the price again.
- **binding is exact:** a token for `cancel_flight` cannot confirm; a token for trip A
  cannot touch trip B; a token issued at ₹12,000 fails if the row says ₹12,000.01.

## [20] Capacity and concurrency (`app/capacity.py`)

- Added per-item per-service-date capacity (flights 6, hotels 3, activities 4).
- A hold reserves one unit in `capacity_reservations`; confirm promotes it; cancel and
  expiry delete it. Search results now carry `capacity_total/used/remaining`.
- The count and the insert happen under `BEGIN IMMEDIATE`, so two simultaneous holds
  cannot both see the last seat.
- **test:** `test_two_threads_cannot_both_take_the_last_seat` starts two threads on a
  barrier with capacity 1. Exactly one hold succeeds, the other gets `NotAvailable`,
  exactly one `HOLD` entry exists, and Bob's available budget is untouched.

## [21] Deferred refunds (`app/bookings.settle_refund`)

- `headroom()` no longer counts `refunds_pending` as spendable. That was a real bug: the
  ledger modelled pending refunds but `headroom` treated them as cash.
- `SETTLE_REFUNDS_IMMEDIATELY=0` keeps refunds pending; `settle_refund` moves them to
  available exactly once and rejects a second settlement with `AlreadyFinal`.
- `describe()` now reports `available` (spendable), `unallocated` (available + held +
  pending) and `spent`, and reconciles `spent + unallocated == budget`.

## [22] Failure injection and a durable rejection log

- `app/faults.py` arms one-shot provider faults (`NotAvailable`, `ProviderTimeout`) for
  tests only. Nothing is armed by default, so a demo cannot hit one by accident.
- `app/audit_persist.py` appends rejections to `data/rejected_actions.jsonl` with
  `fsync`, **outside** the transaction that is about to roll back. This closes the gap
  where a refused saga vanished with its rollback.
- Saga error text was corrected while testing: it used to say the previous booking
  "needs rebooking by hand", which is false — the whole saga is one transaction, so a
  failure restores the original booking. It now says exactly that and reports
  `compensated`.

## [23] Edge security (`app/main.py`)

- Bearer tokens (`TRIP_API_TOKENS`, default `dev-token:traveler`) resolve to a principal.
- A principal can only touch its own trips; `create_trip` may only create for itself.
- `Origin` is allow-listed (localhost by default) per the MCP transport's DNS-rebinding
  guidance. `/health` and `/certificate/verify` stay public.
- `/mcp` also answers `text/event-stream` requests, so a client that asks for SSE gets a
  well-formed event instead of a content-type surprise.

## [24] MCP interoperability

- Server now implements **both** eras on one endpoint: the legacy handshake
  (`2024-11-05` … `2025-11-25`, version echoed from the client's request) and the
  `2026-07-28` modern envelope with `server/discover` returning
  `supportedVersions`, `capabilities`, `serverInfo`, `instructions`.
- **Proof:** `tests/test_mcp_interop.py` boots real uvicorn and drives it with the
  official `mcp` 2.3.0 SDK client over Streamable HTTP: initialize, `tools/list`,
  `tools/call` success, and a tool failure surfacing as `is_error=True` with
  `code=NotFound`.
- **environment note:** installing `mcp` pulled starlette 1.10.0, which breaks
  FastAPI 0.115.6. Pinned back to `starlette<0.42`; recorded in `requirements.txt`.

## [25] The voice agent (`agent/`)

- `agent/api.py` — two adapters with one interface: `HttpApi` (MCP JSON-RPC + bearer) and
  `InProcessApi` (same handlers, no wire, used by tests and the offline demo).
- `agent/brain.py` — a policy, not a transcript. It parses the utterance, then chooses
  tools from **the results it just received**: nearest departure hour, cheapest
  alternative excluding the current booking, best title match, and so on. Numbers always
  come from tool payloads; the brain never computes a price.
- `agent/voice.py` — `speak`/`listen` fall back to text; `--tts`/`--mic` opt into
  `pyttsx3`/`SpeechRecognition` if installed. No key, no hardware, still runs.
- `agent/host.py` — the loop, plus `--script` for a judge script.
- **demos:** `demo/finale_demo.py` (in-process, asserts every figure),
  `demo/voice_finale.py` (starts uvicorn, runs the agent over HTTP, then verifies the
  certificate through the server).

## [26] Errors hit in this phase (all fixed)

| # | Symptom | Cause | Fix |
|---|---|---|---|
| E1 | `FastAPIError: Invalid args for response field` on import | return annotation `JSONResponse \| StreamingResponse` | `response_model=None` on the route |
| E2 | `pip` left starlette 1.10.0 | `mcp` dependency range | pinned `starlette<0.42` |
| E3 | Agent booked Mumbai→Delhi | cities collected in keyword-length order, not spoken order | order by match position, longest alias first at equal position |
| E4 | "No, do not book it" confirmed the booking | YES set contains "book it", checked before NO | refusal checked first; comment records why |
| E5 | Interop test `AttributeError: isError` | SDK 2.3 models use snake_case | read `is_error` with a camelCase fallback |
| E6 | `reconciles` false whenever money was held | it compared `available + spent` to budget, ignoring `held` | reconcile `spent + unallocated`; `unallocated` includes held and pending |
| E7 | Saga message claimed the old booking needed rebooking | copied a distributed-saga assumption into a single-transaction flow | message now states the rollback truth; `compensated` flag reports the attempt |
| E8 | Injected timeout message did not name the fault | default fault text | message now starts with the error code |
| E9 | Over-budget-change test never triggered | chosen replacement genuinely fit the budget | test rebuilt on a Rs 13,000 trip where the replacement cannot fit |
| E10 | Refund test asserted a phrase the server does not say | test bug | asserts "cannot be spent until it clears" |
| E11 | `--quiet` rejected by `voice_finale.py` | flag belongs to `agent.host`, not the demo | ran without it |

## [27] Verification after phase 2

```
pytest -q                         60 passed, 9.1 s
demo/finale_demo.py               exit 0, 7/7 rupee checks
demo/voice_finale.py              exit 0, ledger + signature + pinned figures
official mcp 2.3.0 SDK client     initialize, tools/list, tools/call, is_error path
```

New tests: `test_approval` (8), `test_capacity` (5, incl. a threaded race),
`test_refunds` (2), `test_saga_failures` (5), `test_temporal` (4), `test_auth` (5),
`test_idempotency` (2), `test_property` (20 randomized sequences), `test_agent` (5),
`test_mcp_interop` (1).

## [28] Still not built (and why that is fine)

- **LLM-driven understanding.** The brain is deterministic. An LLM host can be swapped in
  through the same `call()` interface; the approval gate and ledger are unchanged.
- **Real speech services.** `--tts`/`--mic` need local packages; without them it is text.
- **Live providers, multi-currency, group splitting, email/PDF.** Unchanged from phase 1.

## [29] Problem while writing this log

The first attempt to append these sections used a shell heredoc. The command was cut off
before its terminator, so `PROGRESS.md` ended mid-sentence at "the brain is determinis"
and `IMPLEMENTATION_PLAN.md` was never touched. Nothing in `app/` or `agent/` was
involved: the truncation hit the log, not the product. Repaired with direct file edits,
then line counts and section markers re-checked. Kept here because the log is supposed to
record the problems as well as the results.

---

# Phase 3 — documentation and voice-path hardening

## [30] Closing the remaining gaps

- **did:** added `docs/operations.md` (run, every environment variable, pre-demo checks,
  clean run), `docs/developer.md` (layout, money rules, adding a tool, test map) and
  `docs/troubleshooting.md` (symptoms → causes → fixes, deliberate limits). Linked them
  from the README and corrected the stale folder layout in `IMPLEMENTATION_PLAN.md`.
- **problem:** `Brain.turn` let a search refusal escape as an exception. The probe
  `Plan a three night trip from Delhi to Bengaluru …` raised
  `AgentToolError: no flights from Delhi to Bengaluru in the simulator` out of the
  conversation instead of saying it.
- **fix:** every search in `agent/brain.py` now goes through `_search()`, which catches
  `AgentToolError`, records `message` plus `hint` in `last_refusal`, and returns `None`.
  Each caller speaks the refusal; the trip stays usable and the ledger still verifies.
- **problem:** asking "What is my budget?" called `issue_certificate` and
  `export_certificate`. A read-only question signed a certificate, wrote a file, and
  flipped the trip to `completed` (probe: certificates 0 → 1, status `completed`).
- **fix:** budget questions call `_summary()` (a `get_budget` read). Signing is its own
  branch, matched on `receipt` / `sign` / `certificate`, calling `_receipt()`. The
  finale line "Read me my budget and sign the receipt" still takes the receipt path.
- **problem:** `listen(mic=True)` returned the recogniser's raw text while the typed
  path stripped it, so untrimmed utterances reached the policy.
- **fix:** the microphone path strips the recognised text. Silence becomes an empty
  utterance ("I'm listening.") instead of `None`, which would end the session the way
  EOF does.
- **did:** added `tests/test_voice.py` — fake `pyttsx3` and `SpeechRecognition` modules
  for both speech branches, plus the host loop (script, echo, interactive quit,
  unreachable server) — and three agent tests for the two defects above.
- **problem:** after the fixes above, `demo/finale_demo.py` failed at the hotel swap
  (`committed ₹28,000`, no ₹500 fee) while `demo/voice_finale.py` still passed. The
  database said why: `Hotel OceanView` had 3 of 3 units confirmed on 2026-05-01, left
  behind by earlier runs against the persistent `data/trip.db`. Capacity is global and
  cumulative, so the in-process demo became un-runnable after three rehearsals — the
  saga correctly refused a swap it should have been able to make.
- **fix:** `demo/finale_demo.py` now points `DB_PATH`, `DATA_DIR` and `KEYS_DIR` at a
  fresh `tempfile.mkdtemp()` before `init_db()`, matching what `voice_finale.py`
  already did. The demo is repeatable and no longer mutates `data/trip.db` or `keys/`.
- **result:** `pytest -q` → 74 passed; `demo/finale_demo.py` → 7/7 rupee checks on two
  consecutive runs; `demo/voice_finale.py` → ledger, signature and pinned figures green.
- **decision:** `data/` and `keys/` stay git-ignored generated state rather than being
  deleted. `docs/operations.md` documents the clean run (`rm -rf data keys`) and the
  non-destructive alternative (`TRIP_DB=/tmp/rehearsal.db`), because deleting a
  rehearsal database to "tidy up" is how demo state gets lost before a demo.
- **note:** the README no longer points at a PRD path that does not exist in the
  repository; it points at the plan, the log and `docs/`.

## Phase 3 — closing the remaining items [31]

- **did:** added `scripts/check.py`, the local stand-in for CI (GitHub is
  deliberately out of scope here): it runs the suite and both demos, keeps going
  after a failure, and exits non-zero naming whatever went red. Documented in
  `docs/operations.md` and the README test section.
- **did:** archived the stale generated state (`data/`, `keys/`, eight old trips
  and their certificates) out of the tree to a timestamped folder under the system
  temp directory rather than deleting it, so the project now starts from a truly
  empty state and the old artefacts are still recoverable. Both paths are
  git-ignored and are recreated on first run.
- **problem:** the docs promised that *both* demos use throwaway state, but only the
  in-process one did. `demo/voice_finale.py` gave the server a temp `TRIP_DB` and
  nothing else, and `DATA_DIR` / `KEYS_DIR` were module constants with no env
  override, so a "throwaway" rehearsal wrote `keys/private_key.pem` and
  `data/certificates/cert_*.json` into the repository. Evidence: after a clean tree
  and one `scripts/check.py`, the repo had a fresh key pair and an exported
  certificate.
- **fix:** `app/config.py` honours `TRIP_DATA_DIR` and `TRIP_KEYS_DIR` (same pattern
  as `TRIP_DB`); `demo/voice_finale.py` and `tests/test_mcp_interop.py` point both at
  their temp dirs. Documented both variables in `docs/operations.md`.
- **result:** `scripts/check.py` from an empty tree → 74 passed, in-process finale
  7/7 rupee checks, full-stack finale ledger + signature + pinned figures, exit 0,
  and afterwards no `data/` or `keys/` exists in the repository at all.
- **note:** the two things still needing a human are hardware and hosting: real
  `--tts` / `--mic` on a machine with a microphone, and anything GitHub (repo,
  commit, push, Actions) which was explicitly excluded.

## Phase 3 — real speech on the reference machine [32]

The optional speech path had only ever run against fakes. Driving it with a real
voice and a real microphone found two defects, both in `agent/voice.py`.

- **problem:** `--tts` printed nothing. `speak()` returned after talking, so
  `demo/voice_finale.py --tts` produced a log with zero `Agent:` lines — a spoken
  demo with no transcript to read or archive.
- **fix:** `speak()` prints the line first, then talks. The fake-voice test that
  asserted silence now asserts the transcript.
- **problem:** replies were truncated and the demo took 4m19s for what is really
  420 words. `pyttsx3` created a fresh engine per line; its SAPI5 driver returns
  from `runAndWait()` immediately after the first utterance in a process. Measured
  on this machine: a 23-word line returned in 0.16s on a reused engine (queued, not
  spoken) while the first call blocked 43s. The 4m19s was partly speech being
  skipped.
- **fix:** on Windows `agent/voice.py` drives `SAPI.SpVoice.Speak(text, 0)` through
  `pywin32`, one cached voice per process. It is synchronous: 23 words → 10.9s,
  one word → 1.4s, every time. `pyttsx3` remains the path on other platforms.
- **result:** `demo/voice_finale.py --tts` → exit 0, 14 `Agent:` transcript lines,
  all four rupee checks green, 5m42s. The longer wall time is honest: the old run
  was faster because it was not saying most of the text. 420 words at the default
  SAPI rate is minutes of speech.
- **problem:** when the microphone could not be opened, heard nothing within the
  15s timeout, or recognition failed (no network), `listen()` silently fell back
  to `input()` — a voice demo that had quietly become a keyboard demo, and the
  prompt was printed twice (`You: You:`).
- **fix:** the fallback prints one line on stderr naming the reason, and the
  prompt is printed exactly once. Covered by three tests, including the silent
  timeout case.
- **verified on hardware:** SAPI voices enumerate (David, Zira); the default
  microphone opens and captured 126,976 bytes in a 2s recording; `recognize_google`
  returned the right words for a synthesized WAV of "Plan a three night trip from
  Delhi to Mumbai with a budget of forty thousand rupees." What could not be tested
  here is a person speaking into the microphone: playback went to headphones, so
  the acoustic loopback produced silence, which the new stderr line reported
  correctly.
- **note:** the optional packages are installed in `.venv` and listed as a comment
  in `requirements.txt`; they are not required to run or test the project.

---

# Phase 4 — Hackathon finals differentiators (`--llm`, `/xray`, chaos demo)

## [33] LLM brain, Judge Audit X-Ray, and Break-My-System suite

- **did:** Fixed a real sign bug in `app/recommend.py` (`_flight_explanation` had `less` and
  `more` swapped when comparing runner-up flight prices against the top pick).
- **did:** Added `list_tools()` to `agent/api.py` (`HttpApi` + `InProcessApi`) and built
  `agent/llm_brain.py` (`LLMBrain`) using `demo/agent_system_prompt.md` over `httpx`
  with support for both Google Gemini REST (`GEMINI_API_KEY` / `GOOGLE_API_KEY`) and
  OpenRouter / OpenAI-compatible tool-calling (`OPENROUTER_API_KEY` / `OPENAI_API_KEY`),
  Gemini schema sanitization, markdown-stripping for speech, and clean 4xx/network rollback.
- **did:** Wired `--llm`, `--llm-provider`, `--model`, and `--trace` into `agent/host.py`
  and `demo/voice_finale.py`, plus `TRIP_TTS_RATE` and ambient-noise mic calibration into
  `agent/voice.py`.
- **did:** Built the read-only Judge Audit X-Ray Dashboard (`app/xray.py`, `app/xray_ui.py`,
  and `/xray`, `/xray/state`, `/xray/stream` in `app/main.py`) with zero external CDNs:
  live stacked budget partition bar, double-entry journal postings (`Σ = ₹0`), spoken
  approval tokens, saga steps, AI firewall (`rejected_actions.jsonl`), and an interactive
  RSA-2048 `+₹1` tamper lab.
- **did:** Added `demo/chaos_demo.py` (5-attack Break-My-System suite) and `demo/stage.py`
  (one-command hackathon stage launcher), plus `tests/test_llm_brain.py`,
  `tests/test_xray.py`, and `tests/test_recommend.py`.
- **problem:** `demo/stage.py --port 0` initially hung polling port `0` because `_pick_port(0)`
  returned `preferred` (`0`) instead of `sock.getsockname()[1]`. Also observed that the
  environment's `OPENROUTER_API_KEY` had hit its \$10.00 spend cap (`403 Key limit exceeded`).
- **fix:** Fixed `_pick_port` to return `sock.getsockname()[1]`, added OpenRouter key
  balance probing with clean fallback in `demo/stage.py`, and surfaced 401/402/403 API
  diagnostics clearly to stderr in `agent/llm_brain.py`.

---

# Phase 5 — Weak-point fixes & stage superpowers

## [34] 30-city network, Gemini Neural Voice/STT, Voice PIN, Disruption Recovery

- **did:** Expanded `app/inventory.py` and `agent/brain.py` from 4 cities to 30 domestic and
  international hubs with deterministic SHA-256 seeded flights, hotels, and activities
  (keeping `DEL->BOM`, `DEL->GOI`, `BOM->GOI` pinned and `DEL->BLR` explicitly unsupported
  so existing regression and finale assertions stay exact).
- **did:** Upgraded `agent/voice.py` with Gemini Neural TTS (`gemini-3.8-flash-lite-tts` /
  `gemini-3.8-flash-tts` played via Windows `winsound` with Space/Enter TTY barge-in) and
  Gemini multimodal WAV audio transcription (`gemini-flash-lite-latest`) before `recognize_google`
  and keyboard fallbacks.
- **did:** Added spoken Voice PIN enforcement (`set_voice_pin` + salted SHA-256 hash stored
  in `trips.preferences`, `requires_pin` flag in `approvals.request`, constant-time check
  in `approvals.require` without burning tokens on wrong/missing PIN).
- **did:** Added live disruption recovery (`simulate_disruption` tool -> `saga.evaluate_disruption`)
  that detects schedule collisions/cancellations, issues budget-safe replacement quotes,
  and swaps via atomic saga on one confirmation.
- **did:** Added live voice transcript streaming (`POST /xray/transcript`, `transcript` &
  `disruptions` in `app/xray.py`) and AI Financial Firewall framing in `app/xray_ui.py`.
- **did:** Extended `demo/chaos_demo.py` to 7 attacks (Attacks A–G) and added
  `tests/test_inventory_expanded.py`, `tests/test_disruption_and_pin.py`, plus new neural
  voice/STT and transcript tests (`98 passed` total).

---

# Phase 6 — Public MCP compliance & cloud deployment readiness

## [35] Public auth-free `/mcp` mode, stateless external-AI ergonomics, `reset_demo_data`, and cloud configs
- **did:** Added `TRIP_PUBLIC_MCP=1` open hosting mode (`app/config.py`, `app/capacity.py`, `app/main.py`) with zero-auth `/mcp` access, permissive CORS (`OPTIONS` preflight + `Mcp-Session-Id` header exposure), `GET`/`DELETE /mcp`, and higher default capacity (`50`/day); updated `app/mcp.py` `INSTRUCTIONS` and `app/tools.py` for stateless searches (`trip_id` optional), flexible `create_trip` defaults, `hold_*` `next_step` hints, and `reset_demo_data`; created `Dockerfile`, `.dockerignore`, `render.yaml`, `Procfile`, and `tests/test_public_mcp.py` (`102 passed` total).

---

# Phase 7 — Judge hardening, package optimizer, hash-chained ledger & X-Ray wire telemetry

## [36] Complete judge-proof MCP upgrade, adversarial bug fixes, and verifiable audit trail
- **did:** Fixed JSON `float` budget handling at the MCP boundary, expanded the city network to `59` destinations with airport-code/alias & flexible-date parsing, added clear ID-type hints across quote/approval errors, extended `simulate_disruption` to detect collisions against booked activities, added thread-safe RSA key initialization (`_KEY_LOCK`) and CORS header reflection, and turned `GET /` into a dynamic Judge Portal HTML page (in browser) / accurate JSON index; built SHA-256 hash-chained ledger postings (`chain_head_sha256`), `update_budget`, `recommend_trip_packages`, `preview_budget_impact`, MCP `prompts/*`/`resources/*`/`logging/setLevel`, plus Live MCP Wire Feed, hash-chain chips, PIN redaction, and opt-in Judge Audio Monitor in `/xray`; added `tests/test_judge_experience.py` including concurrent public `uvicorn` stress and randomized fuzz tests (`110 passed` total).

---

# Phase 8 — Full-codebase root-cause review & structural fixes

## [37] Systemic audit & root-cause fixes across ledger verification, X-Ray locking, idempotency, dry runs, and CLI retries
- **did:** Replaced cross-trip summing in `db.verify_ledger()` with true per-trip + orphan verification so opposing balance corruptions across two trips cannot cancel out; split read-only `db.ensure_schema()` from `db.init_db()` so 250ms `/xray/stream` reads no longer run `executescript` or `sweep_idempotency()` write locks; unified `db.is_expired()`/`expires_after()` across `approvals.py`, `bookings.py`, and `inventory.py`; fixed `update_budget` `delta_rupees` idempotency hashing on normalized caller intent; reused `inventory.resolve_quote(..., consume=False)` and mirrored capacity/state/hold-expiry rules inside `preview_budget_impact`; enforced trip-window dates on `activity` bookings; hardened JSON body validation (`_read_json_object`), empty JSON-RPC batches (`-32600`), integer arg parsing (`_int`), `call_tool` ownership/type failure logging, `.gitignore` (`keys/`, `.hypothesis/`), `Brain._execute_pending` Voice PIN retry retention, and `voice.listen()`/`host.run` blank-Enter handling; added `tests/test_root_cause_fixes.py` (`116 passed` total).

---

# Phase 9 — Wave 2 audit fixes, GlassEar, Joint Disruption Salvage, EchoSeal, and MCP `2026-07-28`

## [38] Core safety innovations, protocol hardening, and full regression & docs coverage
- **did:** Fixed Wave 2 audit bugs across `app/tools.py` (`_assert_owns` on `create_trip` with `trip_id` and non-scalar `trip_id` rejection, `budget_paise` float/bool rejection, `_bool` for `cancelled="false"`, cross-route search conflicts when `trip_id` is passed, missing `origin`/`destination` field reporting, non-dict `preferences` guard, `get_trip` `spoken`, `create_trip` city names), `app/approvals.py` (wrong booking kind guard), `app/db.py` (`_migrate_schema` for legacy `approvals` & `staged_plans`, `in_transaction` rollback guard), `app/bookings.py` (0-paise refund settlement), `app/certificate.py` (`_statement` using `unallocated_paise`, non-`completed` status while holds/pending refunds exist, `public_key.pem` regeneration, `rowid DESC` export tiebreaker), `app/trips.py` (`assert_bookable` hotel window & flight `depart_at`/`arrive_at` overlap checks), `app/saga.py` (day-2 disruption search, `SETTLE_REFUNDS_IMMEDIATELY=False` ceiling), `app/mcp.py` (`2026-07-28` `ClientSession.discover()` wire fields, `ToolError.hint` in `content[0].text`, strict non-dict `params`/`arguments` rejection), `app/main.py` (`OPTIONS /mcp` `Access-Control-Allow-Private-Network`, `asyncio.to_thread` in `/xray/stream`), `app/config.py` (`urlparse` `is_allowed_origin` for `@`/IPv6, case-insensitive `_env_flag`), `app/audit_persist.py` (recursive `voice_pin`/`pin` redaction), `app/money.py` (`Infinity`/`NaN` guard, `INR`/`Rs` parsing), `app/inventory.py` (`Panjim`, `Dabolim`, comma-suffixed cities, `MM/DD/YYYY`, `tomorrow`), `app/recommend.py` (single-hotel ₹500 warning, bool/str rating guard), `agent/brain.py` (`\bpin\b` word boundary, alphanumeric PIN, `parse_budget` date/night scrubbing, `parse_start` invalid date guard, `AgentToolError` guards), `agent/llm_brain.py` (`max_tool_rounds` rollback, `reset_demo_data` state clearing, Gemini schema sanitization across empty `{}`/`anyOf` and all 32 tools), and `agent/voice.py` (`_ensure_wav` magic-byte check).
- **did:** Built **GlassEar** (`app/trust_voice.py`: `voice_seal`, `canonical_equation`, 6-class `TrapRadar` with `<90m` `TIGHT_BUFFER` warning-only front-loading, `verify_spoken_claim`), **Joint Disruption Salvage** (`app/saga.py`: `solve_disruption_salvage` Tiers 0–3, `staged_plans`, atomic `execute_salvage_plan` with `execute_salvage` approval and deferred-refund liquidity guard), and **Opt-In EchoSeal** (`app/approvals.py` & `app/trust_voice.py`: opt-in via `require_echo=True`, `preferences.echo_seal=True`, or `TRIP_ECHO_SEAL=1`, rejecting missing echo, twin magnitude, city homophone, and verbatim prompt parroting without burning tokens, while passing valid readbacks and `6-Echo-` phonetic airline expansion) — expanding the registry to `32` MCP tools and wiring `/xray` (`VoiceSeal`, `TrapRadar`, `EchoSeal`).
- **did:** Added `tests/test_glass_ear_salvage_echo.py`, extended `tests/test_root_cause_fixes.py` and `tests/test_public_mcp.py`, and updated `README.md`, `docs/operations.md`, `docs/developer.md`, and `PROGRESS.md` (`129 passed` total).
