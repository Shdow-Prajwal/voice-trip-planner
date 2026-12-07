# Security rules: PIN, PROCL, certificates

Short reference for operators running the server and for agents driving it.
Everything here is enforced in code and covered by `tests/test_qa_defects.py`.

## Voice PIN (`set_voice_pin`)

| Rule | Behaviour |
| :--- | :--- |
| First PIN | Anyone who can call the tool may set it. That is the opt-in step for a trip that has no PIN yet. |
| Replacing a PIN | Requires `current_pin` (alias `old_pin`). Without it the call fails with `NotApproved: this trip already has a voice PIN; changing it requires the current PIN`. |
| During a lockout | Refused with `retry_after_seconds`. Re-keying cannot reset a brute-force lockout. |
| Wrong PIN | Five failures inside `APPROVAL_LOCKOUT_SECONDS` (default 300 s) lock every money action on that trip for the rest of the window. |
| Logging | `voice_pin`, `pin` and `current_pin` are redacted from `/xray`, `rejected_actions.jsonl` and MCP error details. |

**Agent guidance:** only call `set_voice_pin` on a trip with no PIN, or pass the
traveler's existing PIN as `current_pin` after they have spoken it. Never guess
it: a wrong guess counts toward the trip lockout.

## PROCL (`require_procl`, `TRIP_PROCL_LOCK=1`)

`request_approval` returns `procl_lock.challenge_words`, `required_cue_groups`
and a spoken `prompt`. The confirmation (`confirm_*`, `change_*`,
`book_activity`, `cancel_*`) must contain a word from **every** required group,
for example `Financial Hub` and `Monday`.

- PROCL is enforced even when EchoSeal (`require_echo`) is also on. A readback
  that carries only the amount and city fails with `details.code=ProclRequired`.
- The destination's own name is removed from its cue group, so saying "Mumbai"
  can never satisfy the Mumbai lock. This was the bypass in the second QA pass.
- Repeated PROCL/Echo mismatch failures void that approval token after
  `APPROVAL_MAX_FAILURES` (default 5) attempts; they do **not** lock the trip's
  money actions. Ask for a fresh approval and read the new phrase.
- `TRIP_PROCL_LOCK=1` forces PROCL for every approval; `require_procl=true` on a
  single call does the same for that call.

**Agent guidance:** read `procl_lock.prompt` aloud verbatim, collect the cue
words from the traveler, and pass them in `spoken_echo` together with the amount
and city/item.

## Certificates (`verify_certificate`, `POST /certificate/verify`)

- Certificates are RSA-2048/SHA-256 over canonical JSON. Issuing uses the
  server's private key.
- Verification accepts `public_key_pem`, but **only the server's own public key
  is trusted**. A rogue key returns
  `{"valid": false, "trusted_key": false, "reason": "that public key is not this
  server's trusted signing key"}` even if the payload signature is internally
  consistent. Omit `public_key_pem` to use the server key.
- A forged or edited payload returns `valid: false`; a malformed key or
  signature returns `valid: false` with the reason.
- The check itself succeeded in both cases, so `isError` stays `false`. Branch
  on `valid` (alias `ok`); `status` is `"valid"` or `"invalid"`. `trusted_key`
  distinguishes "wrong key" from "bad signature".
- `export_certificate` returns the signed document inline (`certificate`), so a
  remote client can archive and re-verify it; the server-side file is a
  secondary copy.

**Operator note:** certificates verify across restarts only while the same
`TRIP_KEYS_DIR` is mounted. Set `TRIP_KEY_PASSPHRASE` to encrypt the private key
at rest, and publish the public key out of band if third parties must verify
archived certificates offline. Certificates issued by a different instance do
not validate here.

## Adjacent rules worth knowing

- **Identity:** `/money/{trip_id}`, `/xray/state`, `/xray/stream` and
  `trip://xray/snapshot` require a caller identity (bearer token, signed page
  cookie, or `x-principal`) and only return that caller's trips.
  `TRIP_XRAY_GLOBAL=1` restores the all-trips dashboard for a private,
  single-tenant demo.
- **MCP sessions:** `initialize` issues `Mcp-Session-Id` bound to the caller's
  principal; reusing it as another principal returns 403, an unknown id 404.
- **Demo reset:** `reset_demo_data` is refused unless the operator starts the
  server with `TRIP_ALLOW_DEMO_RESET=1`.
- **Expiry:** holds 300 s, quotes 900 s, approval tokens 180 s, staged salvage
  plans 300 s. All four are stated in the tool descriptions.
