# Troubleshooting

Every entry here is a symptom that has actually occurred during this build, or a
limitation that is deliberate. Where a cause was a real bug, the fix is described.

## Running it

**`ModuleNotFoundError: No module named 'fastapi'` / `'hypothesis'`**
You are on the system interpreter, not the venv. Use
`.venv/Scripts/python.exe -m pytest -q` (or `.venv/bin/python` on Linux/macOS).
The bare `python` on this machine has none of the pinned packages.

**`UnicodeEncodeError: 'charmap' codec can't encode character '\u20b9'`**
The Windows console defaults to cp1252, so `₹` and `→` crash `print`. Both demos call
`agent.voice.configure_console()` before writing anything, which reconfigures stdout
and stderr to UTF-8 with `errors="replace"`. If you write a new entry point, call it
first; the text itself is unchanged.

**`./.venv/Scripts/python.exe: No such file or directory` in a backgrounded server**
`cd dir && uvicorn ... &` backgrounds the *whole* list, so the `cd` only applied inside
the background subshell and the foreground shell was still elsewhere. Make `cd` its own
statement, then background the server.

**`FastAPIError: Invalid args for response field` on import**
A route returning `JSONResponse | StreamingResponse` needs `response_model=None`. It is
set on `/mcp` for this reason.

**Starlette 1.x breaks FastAPI 0.115**
Installing `mcp` can pull starlette 1.x. `requirements.txt` pins `starlette<0.42`
under the fastapi pin. Reinstall from `requirements.txt` if `pip` upgrades it.

## Talking to it

**The agent booked the trip backwards (Mumbai→Delhi)**
Cities used to be collected in keyword-length order. `_cities()` now orders by match
position and prefers the longest alias at the same position, so "New Delhi to Mumbai"
keeps its direction.

**"No, do not book it" confirmed the booking**
The YES set contains "book it", and yes used to be checked first. Refusal is now
checked first, with a comment recording why. If you extend `YES`/`NO`, keep that order.

**The agent says "I could not hold that flight: …" instead of guessing**
That is correct behaviour: the refusal carries the server's `message` and `hint`, and
nothing was charged. Read the message; it usually names the shortfall or the conflict.

**"no flights from Delhi to Bengaluru in the simulator"**
The simulator only has Delhi–Mumbai, Delhi–Goa and Mumbai–Goa flights (see
`app/inventory.py`). The agent reports this and offers another route rather than
pretending; it does not raise. Unknown cities raise `InvalidInput` with the
`known_cities` list.

**The agent asks for the trip again after I said something**
Anything that is not a yes/no while a confirmation is pending replaces the pending
action. That is deliberate: a new instruction needs a new search and a new approval.

**`--quiet` is rejected by `demo/voice_finale.py`**
`--quiet` belongs to `agent.host`, not the demo. Run
`python -m agent.host --script demo/voice_finale.txt --quiet`.

**No sound with `--tts`, or `--mic` types instead of listening**
Speech is optional and not in `requirements.txt`. On Windows the voice comes from SAPI
via `pywin32` (already installed); on other platforms it needs `pyttsx3`. Listening
always needs `SpeechRecognition` + `PyAudio`, and Google's free endpoint, so a network:

```bash
.venv/Scripts/python.exe -m pip install pyttsx3 SpeechRecognition PyAudio
```

Without them, `speak` prints and `listen` reads a line. No cloud key is required, and
nothing fails when audio is absent. When `--mic` was asked for, the fallback now says
why on stderr (`[microphone unavailable (...); type instead]`) instead of silently
switching to the keyboard.

**The browser orb speaks with the robotic web voice instead of Gemini**
`POST /voice/session` reports `has_gemini_tts`; when it is `false` the server has no
`GEMINI_API_KEY`/`GOOGLE_API_KEY` (locally that means no `.env` — copy `.env.example`
and paste the key), so the page deliberately uses `speechSynthesis` and
`SpeechRecognition`. The server also prints a one-line `[voice] No GEMINI_API_KEY...`
notice on stderr the first time a session is created.

When the key *is* set, `POST /voice/tts` returns `reason` instead of audio, e.g.
`no_key`, `gemini-3.8-flash-lite-tts:rate_limited`, `...:http_404` (model not
available for this key) or `...:empty_audio`. The orb logs that reason as
`[voice] Gemini TTS unavailable (attempt N): ...` and retries that same line three
times over about two seconds, so a transient 429 does not cost the line its voice.

Fallback is decided **per line**: if those retries still produce no audio, only that
line is spoken by the browser voice and the next line asks Gemini again. There is no
session-wide cooldown any more, because one dropped chunk used to make the whole
conversation robotic. To remove the browser voice entirely, fix the key or the model
name shown in the reason (see `agent/voice.py` `_TTS_MODELS`).

**`--tts` cut replies off, or took minutes**
The old path created a fresh `pyttsx3` engine per line. Its SAPI5 driver returns from
`runAndWait()` immediately after the first utterance in a process, so later replies
were queued and truncated while the first one blocked. `agent/voice.py` now drives
SAPI's `Speak(text, 0)` directly on Windows, which is synchronous and returns when the
sentence has been said. A spoken finale therefore takes minutes: it reads all 420 words
of the agent's replies at the default rate.

## Money and state

**`OverBudget` when the trip clearly has money left**
`headroom` is `budget_available` only. Held money and pending refunds are not
spendable. A pending refund stays in `refunds_pending` until `settle_refund` (or until
`SETTLE_REFUNDS_IMMEDIATELY=1`, the default, settles it in the same transaction).

**`reconciles` was false whenever money was held**
It compared `available + spent` to the budget and ignored `held`. It now compares
`spent + unallocated`, where `unallocated` includes held and pending.

**A refund settled twice invented money**
`settle_refund` rejects a second settlement with `AlreadyFinal`. If you add a new
settlement path, post it through `ledger.post` and let the partition check catch you.

**`LedgerError: refusing to post an unbalanced entry`**
A money move did not sum to zero. This is a bug in the caller, never user error; the
error payload contains the offending moves.

**`LedgerError: posting would break the budget invariant`**
The entry balanced but pushed a bucket negative or changed the partition. Check that
every new posting kind preserves the table in `docs/developer.md`.

**`NotApproved: that action needs an explicit yes …`**
The tool needs `approval_token` from `request_approval`. Read `phrase` aloud first,
then pass the token. A token is bound to one action, target, trip and amount.

**`NotApproved: the price changed after that approval`**
The row's price moved between the phrase and the action. Say the new price and request
a fresh approval; never adjust the token.

**`NotApproved: that approval was already used`**
Tokens are single use. A failed action does **not** consume one (the consumption is in
the same transaction as the effect), so a genuine retry can reuse it.

**`HoldExpired` on confirm**
The 300 s hold TTL passed and the sweep released the funds. Search again and re-hold.
`HOLD_TTL_SECONDS` raises the window if a slow rehearsal keeps hitting it.

**`QuoteExpired` on hold**
Quotes live for 900 s. Search again; the price is re-quoted, never carried over.

**`NotAvailable` on hold**
Someone took the last unit (capacity is global across trips, by design). Nothing was
charged. Search again for the next available option.

**A rehearsal demo fails at the hotel swap, but it worked the first time**
Capacity is global and cumulative per item per service date (hotels: 3). Repeating the
demo against one persistent `data/trip.db` eventually exhausts `Hotel OceanView` on the
demo date, so the saga refuses the swap with `NotAvailable` and leaves the original
booking in place — correct behaviour, confusing symptom. Both demos now use a fresh
temp database per run, and point `TRIP_DATA_DIR` / `TRIP_KEYS_DIR` at temp dirs too,
so no key or certificate lands in the repository. If you drive the server by hand,
delete `data/trip.db` (it is git-ignored) or start the server with `TRIP_DB` pointed
at a fresh path.

**A change failed mid-swap — is my booking gone?**
No. The whole saga runs in one transaction, so a failure rolls back and the original
booking stands. The error says so and reports `compensated`. A "rejected plan" is never
logged in `saga_log` because that row would be rolled back with everything else; the
durable record is `data/rejected_actions.jsonl`.

**I need an audit of refusals**
`data/rejected_actions.jsonl`, appended with `fsync` outside the transaction. It
survives the rollback that erases the database effects of the refusal.

## Certificates

**`verify` says invalid, but I did not change anything**
The payload is canonicalised with sorted keys and no whitespace before signing. If you
re-serialise it yourself (for example with `json.dumps(payload, indent=2)`), the bytes
change and the signature fails. Pass the payload object, not a re-formatted string.

**`no public key on the server; pass public_key_pem explicitly`**
`keys/public_key.pem` does not exist yet because no certificate has been issued in this
data directory. Issue one, or pass the key you already have.

**`export_certificate` says no email was sent**
Correct: this build has no mail provider. It writes
`data/certificates/<cert_id>.json` and says so out loud rather than claiming delivery.

## Deliberate limitations

- Providers are a deterministic simulator. Every search response says
  `"provider": "simulator"`; no live availability is claimed.
- Understanding is rule-based, not an LLM. It is deterministic and auditable; an LLM
  can be swapped in behind `agent/api.py`.
- Speech needs local packages; cloud STT/TTS is not wired and no key is required.
- Group cost-splitting, multi-currency/FX, email delivery and PDF receipts are not
  built.
- The signing key is generated into `keys/` unencrypted. A real deployment belongs in
  a KMS with the public key published out of band.
