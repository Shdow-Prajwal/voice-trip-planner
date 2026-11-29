# Voice Trip Planner — Implementation Plan

Source document: `Downloads/deep-research-report.md` (PRD, "No Screens" voice travel agent).
Plan owner: build agent. Progress log: `PROGRESS.md` (append-only, minute detail).

---

## 1. What we are actually building

A **headless MCP server** that a voice agent drives. There is no UI. Every planning and
booking action is an MCP tool with a strict JSON schema. The server — not the LLM — owns
state, money, and invariants.

The demo bar (from the PRD finale):

1. Judge describes a trip by voice: origin, destination, dates, budget, preferences.
2. Agent searches + recommends flights, hotels, activities with spoken justifications.
3. Judge changes their mind **twice** (rebook flight, switch hotel).
4. Judge **cancels one booking** at the end.
5. Every rupee reconciles to the stated budget, provably, at the end.

So correctness beats features. The three things that must be bulletproof:

- **Money**: integer paise, double-entry postings, invariant checked on every transaction.
- **State**: booking state machine with legal transitions only, idempotent mutations.
- **Audit**: every action reproducible, plus a signed reconciliation certificate.

---

## 2. Deviations from the PRD (decided, with reasons)

These are corrections, not omissions. Recorded here so reviewers see intent.

### D1. The PRD's ledger postings are not double-entry

The PRD states `commit: debit HeldFunds, credit Committed` and
`cancel: debit Budget, credit Penalties`. Debit-both / credit-both pairs are not
double-entry — a real entry has equal debits and credits across *different* accounts,
and `Committed` (an expense) cannot be credited against `Penalties` (also revenue-ish)
without a contra account.

**Decision:** model the trip budget as a closed set of *buckets* that must always sum to the
initial budget, and record each money move as a signed posting pair that sums to zero.
Bucket balances are materialised for fast reads and cross-checked against the raw postings
on every verification.

```
budget_available + held + committed + refunds_pending + penalties_spent == initial_budget
```

| Event | Postings (signed, sum = 0) |
|---|---|
| `HOLD` | `budget_available -= a`, `held += a` |
| `COMMIT` | `held -= a`, `committed += a` |
| `RELEASE_HOLD` | `held -= a`, `budget_available += a` |
| `CANCEL_CONFIRMED` (a, penalty p) | `committed -= a`, `penalties_spent += p`, `refunds_pending += (a - p)` |
| `SETTLE_REFUND` (r) | `refunds_pending -= r`, `budget_available += r`, `refunds_settled += r` |

`penalties_spent` and `refunds_settled` are monotonic counters (money that left / money that
came back for good), so they are excluded from the partition identity — they are reported,
not accumulated into available funds. Verified: every transition above preserves the identity.

### D2. The PRD's own demo arithmetic does not reconcile

The scripted finale says total spent `₹26,500` of `₹40,000` with `₹13,500` returned, while also
charging a `₹500` cancellation penalty on the hotel. `26,500 + 13,500 = 40,000` ignores the
penalty. The correct statement is **spent ₹27,000 (₹26,500 bookings + ₹500 penalty), available
₹13,000**. The PRD's certificate example has the same defect (`Total spent ₹26,500. Final
balance ₹13,500` after a ₹500 fee).

**Decision:** implement the arithmetic correctly and have the demo assert it. The certificate
always prints the penalty line separately so the identity is visible to judges.

### D3. Refunds settle synchronously in the simulator

PRD wanted async settlement. An async refund makes "every rupee reconciles" untestable inside a
10-minute demo. **Decision:** keep the `refunds_pending` bucket and the explicit
`settle_refund` step (so the machinery is real), but the simulated provider settles instantly.
A `SETTLE_REFUND` posting happens in the same saga; the bucket returns to zero. The certificate
reports `refunds_settled` so nothing is hidden.

### D4. Price drift is replaced by expiring quotes

PRD had "5% drift per day closer to departure" while also promising stable prices. **Decision:**
search returns options carrying a `quote_id` with a TTL. Holds must present a live quote, and the
committed price is *always* the quoted price. This eliminates the drift/commit mismatch instead of
pretending to handle it.

### D5. Real provider APIs are out of scope; the simulator is the product

Seeded, deterministic inventory. Documented as such in the README and in every search response
(`provider: "simulator"`), so nobody mistakes it for live availability.

### D6. Out of scope (stretch goals in the PRD)

Group cost-splitting, multi-currency/FX, real email delivery, AR/blogging. The `send_certificate`
tool is a stub that writes the certificate to disk and returns what it *would* have emailed.

---

## 3. Stack (fixed)

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.11 | available locally, integer math, sqlite in stdlib |
| Transport | FastAPI + Uvicorn | MCP over JSON-RPC 2.0 POST, plus `/health` |
| Store | SQLite (WAL) | single-file, transactional, no server to run during a demo |
| Money | `int` paise, no floats anywhere | the only way to reconcile exactly |
| Signing | `cryptography` RSA-2048 + SHA-256 | certificate judges can verify with the public key |
| Tests | pytest | ledger properties + full finale replay |

No ORM. Explicit SQL, one connection helper, everything inside `BEGIN IMMEDIATE` transactions.

---

## 4. Folder layout

```
Desktop/voice-trip-planner/
  IMPLEMENTATION_PLAN.md     this file
  PROGRESS.md                append-only build log
  README.md                  how to run, tool list, demo commands
  requirements.txt
  .gitignore
  app/
    __init__.py              version
    config.py                paths, TTLs, penalty policy, capacity, auth, settlement
    money.py                 paise parsing/formatting, INR helpers
    errors.py                error taxonomy -> MCP error payloads
    db.py                    connection, schema, transaction helper, ledger verification
    ledger.py                postings, buckets, invariant assertion, reporting
    inventory.py             seeded flights/hotels/activities, expiring quotes
    capacity.py              seats/rooms/slots: reserve, promote, release
    approvals.py             spoken-confirmation tokens bound to action/target/amount
    faults.py                opt-in provider faults for tests
    audit_persist.py         durable rejected-action log, written outside the rollback
    bookings.py              state machine: hold/confirm/cancel, refunds, expiry sweep
    trips.py                 trip creation, budget headroom, temporal constraints, status
    saga.py                  orchestrated saga with compensations + log
    recommend.py             deterministic scoring, Pareto front, explanations
    certificate.py           reconciliation payload + RSA sign/verify
    tools.py                 tool registry: JSON schemas + dispatch (the MCP surface)
    mcp.py                   JSON-RPC 2.0, both protocol eras
    main.py                  FastAPI app, auth, Origin checks, SSE
  agent/
    api.py                   HttpApi (MCP over HTTP) and InProcessApi
    brain.py                 the conversation policy
    voice.py                 speech in/out with text fallback
    host.py                  the loop and CLI
  tests/
    conftest.py              per-test DB, key dir, data dir, cleared faults
    test_ledger.py           posting pairs, identity, tamper detection, INR grouping
    test_lifecycle.py        budget refusal, idempotency, expiry, illegal transitions
    test_approval.py         tokens bound to action/trip/target/amount, single use
    test_capacity.py         capacity accounting, threaded race for the last seat
    test_refunds.py          pending refunds are not spendable; one settlement
    test_saga_failures.py    injected faults leave the original booking intact
    test_temporal.py         flight vs checkout, trip window, consistent itineraries
    test_auth.py             bearer tokens, trip ownership, Origin allow-list
    test_idempotency.py      key reuse with different arguments, retention sweep
    test_property.py         random action sequences keep the partition exact
    test_agent.py            the spoken script drives real tool calls
    test_voice.py            speech fallback, host loop, CLI
    test_server.py           handshake, discover, tools/list, isError, auth
    test_mcp_interop.py      official mcp SDK client over real HTTP
  demo/
    finale_demo.py           in-process finale, asserts every rupee
    voice_finale.py          full stack: uvicorn + agent over HTTP + verification
    voice_finale.txt         the judge's lines
    agent_system_prompt.md   system prompt + tool contract for a voice LLM
  docs/
    operations.md            running, configuring, checking, clean run
    developer.md             invariants, adding a tool, test map
    troubleshooting.md       symptoms, causes, fixes, deliberate limits
```

The tree above is the current code. The phase list in section 5 is the original build
order, kept as history: phases 3–9 were reworked during the review response recorded in
section 12, which is why `capacity`, `approvals`, `faults`, `audit_persist` and the whole
`agent/` package do not appear in it.

---

## 5. Phases

Each phase ends with a `PROGRESS.md` entry (what ran, what broke, what was decided).

**Phase 0 — Skeleton.** Folder, venv, requirements, config, money helpers, errors. Smoke test
that the package imports.

**Phase 1 — Ledger.** Schema, `ledger.py` with `post()` (asserts sum-zero), bucket reads,
`verify_ledger()` that recomputes everything from postings and compares to materialised
balances. Tests: each transition preserves the identity; a corrupted posting is detected.

**Phase 2 — Inventory + quotes.** Seeded DEL→BOM/DEL→GOA flights, Mumbai/Goa hotels (3n
pricing), activities. Quote issuance with TTL and single-use consumption.

**Phase 3 — Booking lifecycle.** `hold` (creates hold posting), `confirm` (commit posting,
provider ref), `cancel` (two paths: held → release, confirmed → penalty + refund + settle),
`expire_holds` sweep. Idempotency table replaying stored responses. Over-budget refusal with
the exact shortfall in the error message.

**Phase 4 — Itinerary + budget.** Trip aggregate, headroom = `available + refunds_pending`,
constraint checks (arrive-before-checkin, no double-booking same kind, dates inside trip).

**Phase 5 — Recommendations.** Deterministic scoring with the user's stated preference,
Pareto front, and code-generated explanation strings (`why` field). No LLM in this path, so
explanations cannot hallucinate.

**Phase 6 — Recommendations → Saga.** Orchestrated change flow: `change_flight` = cancel old +
book new, with compensation (re-book old) if the new booking fails on budget. Saga log rows.

**Phase 7 — MCP surface.** Tool registry with JSON schemas, JSON-RPC 2.0
(`initialize`, `tools/list`, `tools/call`), FastAPI app, `/health`.

**Phase 8 — Certificate.** Canonical JSON payload, RSA signing, `verify_certificate()` endpoint,
private key written to disk with restricted note, public key exported.

**Phase 9 — Demo + docs.** Scripted finale, README, agent system prompt.

**Phase 10 — Verification.** `pytest` green, server boot smoke test, finale replay output pasted
into PROGRESS.md, plan audited against the PRD requirement list.

---

## 6. Acceptance criteria (self-checked at the end)

| # | Criterion | Checked by |
|---|---|---|
| A1 | No tool call can create money | ledger identity assertion in `post()` |
| A2 | Every booking change is a legal transition | `bookings.py` transition table |
| A3 | Over-budget selection is refused with the shortfall | `test_lifecycle.py` |
| A4 | Double `hold` with the same idempotency key charges once | `test_lifecycle.py` |
| A5 | Expired hold returns funds automatically | `test_lifecycle.py` |
| A6 | Cancel-with-penalty splits correctly | `test_ledger.py` |
| A7 | Finale replay ends with identity holding and exact figures | `test_finale.py` |
| A8 | Certificate signature verifies, and fails if payload is edited | `test_finale.py` |
| A9 | Server answers `tools/list` and `tools/call` over JSON-RPC | manual smoke test in Phase 10 |
| A10 | Zero floats in the money path | grep for `/ 100`, `float(`, `Decimal` in `app/` |

---

## 7. Known risks

- **Hold TTL vs. demo speed.** Holds default to 300 s; a slow judge could hit expiry and see a
  correct-but-confusing "hold expired". Mitigated by a generous TTL and a clear error message.
- **Saga compensation cannot always succeed** (e.g. the old flight is gone). Then the trip is left
  in a *known, logged* state with a `saga_failed` audit row and a spoken instruction — never a
  silent inconsistency.
- **SQLite concurrency** is irrelevant at demo scale, but every mutation still takes
  `BEGIN IMMEDIATE` so the same code would behave under load.

---

## 12. Phase 2: post-review hardening (implemented)

The review's verdict was "test-backed booking backend, not yet a voice application".
Phase 2 closed that difference without rebuilding the money core.

| # | Requirement | Implementation | Proof |
|---|---|---|---|
| A11 | Agent decides from tool results | `agent/brain.py`; no hardcoded tool sequence or price | `test_agent` (5 tests) |
| A12 | Independent MCP client works | official `mcp` 2.3.0 client over Streamable HTTP | `test_mcp_interop` |
| A13 | Money needs explicit approval | token bound to action/target/trip/amount/TTL, single use | `test_approval` (8) |
| A14 | No double-sell of the last seat | capacity reservations under `BEGIN IMMEDIATE` | `test_capacity` threaded race |
| A15 | Pending refunds are not spendable | `headroom` = available only; `settle_refund` once | `test_refunds` |
| A16 | Failed changes are atomic and auditable | rollback + JSONL rejection log outside the transaction | `test_saga_failures` (5) |
| A17 | Endpoint is not open | bearer auth, trip ownership, Origin allow-list | `test_auth` (5) |
| A18 | Invariant holds after arbitrary sequences | Hypothesis-generated sequences | `test_property` (20 examples) |

### New deviations

- **D7 — approval is server-generated, not model-asserted.** The phrase and the amount
  both come from database rows, so a model cannot approve a ₹25,000 booking by claiming
  the traveler agreed to ₹15,000: the token carries the resolved amount.
- **D8 — local calls trust the caller, the wire does not.** `tools.call_tool(..., principal)`
  enforces ownership only when a principal is supplied (always true over HTTP). In-process
  demos are trusted by construction; the security tests go through HTTP.
- **D9 — capacity is global, not per trip.** Two travelers genuinely compete for the same
  seat, which is what makes the race test meaningful.
- **D10 — `remaining_budget` means spendable; `unallocated` means not yet spent.**
  Reconciliation is `spent + unallocated == budget`. A single ambiguous "remaining"
  number is how the pending-refund bug stayed hidden.
- **D11 — saga compensation is honest about the local transaction.** The change runs in
  one transaction, so a failure rolls back; the compensating re-hold is what a provider
  that cannot un-cancel would need. Error text and the `compensated` flag say so.

### Protocol support

| Era | Entry point | Versions |
|---|---|---|
| Legacy handshake | `initialize` + `notifications/initialized` | 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25 |
| Modern envelope | `server/discover` (no handshake) | 2026-07-28 |

Responses are JSON, or a single SSE event when the client asks for `text/event-stream`.
Interoperability is proven by `tests/test_mcp_interop.py`, which runs the official SDK
client against a real uvicorn process rather than against our own helpers.

---

## 13. Phase 3: documentation and voice-path hardening (implemented)

The remaining work was documentation plus two defects found by driving the agent with
inputs the simulator cannot serve. No product surface was added.

| # | Requirement | Implementation | Proof |
|---|---|---|---|
| A19 | An unavailable route is spoken, not raised | `Brain._search` catches `AgentToolError`; every caller speaks the message plus hint | `test_agent::test_agent_reports_an_unsupported_route_without_crashing` |
| A20 | Reading the budget has no side effects | `_summary` is a `get_budget` read; `_receipt` is the only path that signs and exports | `test_agent::test_asking_for_the_budget_does_not_sign_a_certificate` |
| A21 | The speech fallback is exercised | fake SAPI / `pyttsx3` / `SpeechRecognition` modules drive every branch; a spoken run also prints its transcript | `test_voice` (14 tests) |
| A22 | The host loop and CLI are covered | scripted run, echo on/off, interactive quit, unreachable server | `test_voice` (4 tests) |
| A23 | Operator and developer docs exist | `docs/operations.md`, `docs/developer.md`, `docs/troubleshooting.md` | present and linked from the README |
| A24 | Demo and test runs leave the repository untouched | `TRIP_DATA_DIR` / `TRIP_KEYS_DIR` overrides; both demos and the interop test point them at temp dirs | `scripts/check.py` leaves no `data/` or `keys/` behind |

Deliberate scope: no live providers, no cloud speech, no UI. What closed here was
documentation and defects in the existing agent, not missing product surface.
