"""Reconciliation certificate: the judge-facing receipt.

The payload is built only from database rows (never from anything the LLM
says), canonicalised, hashed, and signed with RSA-2048/SHA-256. Editing any
figure breaks the signature, which is what makes the "every rupee" claim
checkable rather than asserted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import config, db, ledger, saga, trips, trust_voice
from .errors import InvalidInput
from .money import format_inr_short

# Resolved per call so tests (and a relocated data dir) can point elsewhere.
def _private_key_path() -> Path:
    return config.KEYS_DIR / "private_key.pem"


def _public_key_path() -> Path:
    return config.KEYS_DIR / "public_key.pem"


def public_key_pem() -> str | None:
    """Return the server's public key PEM if generated, else None."""
    path = _public_key_path()
    return path.read_text(encoding="utf-8") if path.exists() else None


_KEY_LOCK = threading.Lock()


def _passphrase() -> bytes | None:
    raw = config.KEY_PASSPHRASE
    return raw.encode("utf-8") if raw else None


def _write_private_key(private_key: rsa.RSAPrivateKey) -> None:
    passphrase = _passphrase()
    encryption = (
        serialization.BestAvailableEncryption(passphrase)
        if passphrase
        else serialization.NoEncryption()
    )
    _private_key_path().write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=encryption,
        )
    )
    # Best effort: keep the secret readable only by the service account.
    try:
        os.chmod(_private_key_path(), 0o600)
    except OSError:
        pass


def _ensure_keys() -> tuple[rsa.RSAPrivateKey, str]:
    with _KEY_LOCK:
        config.ensure_dirs()
        passphrase = _passphrase()
        if _private_key_path().exists():
            raw = _private_key_path().read_bytes()
            try:
                private_key = serialization.load_pem_private_key(raw, password=passphrase)
            except TypeError:
                if passphrase is None:
                    raise
                # A key created before TRIP_KEY_PASSPHRASE was set is still
                # unencrypted; load it and re-wrap it in place.
                private_key = serialization.load_pem_private_key(raw, password=None)
                assert isinstance(private_key, rsa.RSAPrivateKey)
                _write_private_key(private_key)
            assert isinstance(private_key, rsa.RSAPrivateKey)
            public_pem_bytes = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
            )
            if not _public_key_path().exists():
                _public_key_path().write_bytes(public_pem_bytes)
            public_pem = public_pem_bytes.decode()
        else:
            private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            _write_private_key(private_key)
            public_pem_bytes = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            _public_key_path().write_bytes(public_pem_bytes)
            public_pem = public_pem_bytes.decode()
        return private_key, public_pem


def canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sign(payload: dict[str, Any]) -> tuple[str, str, str]:
    body = canonical(payload)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    private_key, public_pem = _ensure_keys()
    signature = private_key.sign(body.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return digest, base64.b64encode(signature).decode("ascii"), public_pem


def build_payload(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    trip = trips.get_trip(conn, trip_id)
    money = ledger.describe(conn, trip_id)
    verification = db.verify_ledger(conn, trip_id)

    booking_rows = conn.execute(
        "SELECT * FROM bookings WHERE trip_id = ? ORDER BY created_at, rowid", (trip_id,)
    ).fetchall()
    line_items = []
    for row in booking_rows:
        refund = conn.execute(
            "SELECT amount_paise, penalty_paise, status FROM refunds WHERE booking_id = ?", (row["id"],)
        ).fetchone()
        line_items.append(
            {
                "booking_id": row["id"],
                "kind": row["kind"],
                "item_id": row["item_id"],
                "title": row["title"],
                "status": row["status"],
                "price_paise": int(row["price_paise"]),
                "price": format_inr_short(int(row["price_paise"])),
                "refund_paise": int(refund["amount_paise"]) if refund else 0,
                "penalty_paise": int(refund["penalty_paise"]) if refund else 0,
                "provider_ref": row["provider_ref"],
            }
        )

    return {
        "certificate_version": 1,
        "issued_at": db.utcnow(),
        "trip": {
            "trip_id": trip["trip_id"],
            "user_id": trip["user_id"],
            "origin": trip["origin"],
            "destination": trip["destination"],
            "start_date": trip["start_date"],
            "end_date": trip["end_date"],
            "nights": trip["nights"],
        },
        "money": money,
        "ledger": {
            "ok": verification["ok"],
            "problems": verification["problems"],
            "balances_paise": verification["balances"],
            "partition_paise": verification["partition_paise"],
            "chain_head_sha256": verification.get("chain_head_sha256"),
            "chain_length": verification.get("chain_length"),
            "voice_seal": trust_voice.voice_seal(verification.get("chain_head_sha256")),
        },
        "line_items": line_items,
        "journal": ledger.entries(conn, trip_id),
        "saga_log": saga.history(conn, trip_id),
    }


def _statement(payload: dict[str, Any]) -> str:
    money = payload["money"]
    return (
        f"Budget {format_inr_short(money['initial_budget_paise'])}. "
        f"Live bookings hold {format_inr_short(money['committed_paise'])}, "
        f"cancellation fees cost {format_inr_short(money['penalties_paise'])}, "
        f"refunds returned so far total {format_inr_short(money['refunds_settled_paise'])} "
        f"across all changes (cumulative, not a balance), "
        f"and {format_inr_short(money['unallocated_paise'])} is unallocated. "
        f"{format_inr_short(money['spent_paise'])} spent plus "
        f"{format_inr_short(money['unallocated_paise'])} unallocated equals "
        f"{format_inr_short(money['initial_budget_paise'])}. "
        f"Ledger verification: {'passed' if payload['ledger']['ok'] else 'FAILED'}."
    )


def issue(conn: sqlite3.Connection, trip_id: str) -> dict[str, Any]:
    payload = build_payload(conn, trip_id)
    payload["statement"] = _statement(payload)
    certificate_id = db.new_id("cert")
    payload["certificate_id"] = certificate_id
    digest, signature, public_pem = _sign(payload)

    conn.execute(
        "INSERT INTO certificates(id, trip_id, payload, digest, signature, created_at) VALUES(?,?,?,?,?,?)",
        (certificate_id, trip_id, canonical(payload), digest, signature, db.utcnow()),
    )
    money = payload["money"]
    if int(money["held_paise"]) == 0 and int(money["refunds_pending_paise"]) == 0:
        trips.set_status(conn, trip_id, "completed")
    db.audit("certificate.issued", trip_id=trip_id, digest=digest)
    seal = payload["ledger"]["voice_seal"]
    eq = trust_voice.canonical_equation(money)
    return {
        "certificate_id": certificate_id,
        "digest_sha256": digest,
        "signature_b64": signature,
        "public_key_pem": public_pem,
        "payload": payload,
        "statement": payload["statement"],
        "voice_seal": seal,
        "spoken_equation": eq,
        "spoken": (
            f"{payload['statement']} "
            f"I have signed the reconciliation certificate, digest {digest[:16]}. "
            f"Seal {seal}."
        ),
    }


def verify(payload: dict[str, Any], signature_b64: str, public_key_pem: str | None = None) -> dict[str, Any]:
    """Verify a certificate. Any edited figure changes the body and fails here."""
    if not isinstance(payload, dict):
        raise InvalidInput("payload must be the certificate object")
    if not signature_b64:
        raise InvalidInput("signature_b64 is required")
    pem = public_key_pem
    if pem is None:
        if not _public_key_path().exists():
            raise InvalidInput("no public key on the server; pass public_key_pem explicitly")
        pem = _public_key_path().read_text(encoding="utf-8")
    body = canonical(payload)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    try:
        public_key = serialization.load_pem_public_key(pem.encode("utf-8"))
        # Only this server's own signing key is trusted. Without this check a
        # caller can hand over a rogue key and self-signed payload and be told
        # the forged certificate is valid.
        trusted_key = True
        server_path = _public_key_path()
        if server_path.exists():
            server_key = serialization.load_pem_public_key(server_path.read_text(encoding="utf-8").encode("utf-8"))
            trusted_key = public_key.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            ) == server_key.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        if not trusted_key:
            return {
                "valid": False,
                "trusted_key": False,
                "reason": "that public key is not this server's trusted signing key",
                "digest_sha256": digest,
            }
        public_key.verify(base64.b64decode(signature_b64), body.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return {"valid": False, "reason": "signature does not match the payload", "digest_sha256": digest}
    except Exception as exc:  # malformed key or signature
        return {"valid": False, "reason": f"could not verify: {exc}", "digest_sha256": digest}
    return {
        "valid": True,
        "trusted_key": True,
        "digest_sha256": digest,
        "certificate_id": payload.get("certificate_id"),
    }


def write_to_disk(conn: sqlite3.Connection, trip_id: str, directory: Path | None = None) -> Path:
    """The 'email' step in the demo: write the signed certificate next to the app."""
    directory = directory or (config.DATA_DIR / "certificates")
    directory.mkdir(parents=True, exist_ok=True)
    record = conn.execute(
        "SELECT id, payload, digest, signature FROM certificates WHERE trip_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (trip_id,),
    ).fetchone()
    if record is None:
        raise InvalidInput("no certificate has been issued for this trip yet")
    path = directory / f"{record['id']}.json"
    path.write_text(
        json.dumps(
            {
                "certificate_id": record["id"],
                "digest_sha256": record["digest"],
                "signature_b64": record["signature"],
                "payload": json.loads(record["payload"]),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path
