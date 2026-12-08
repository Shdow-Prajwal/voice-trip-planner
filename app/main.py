"""FastAPI app: the MCP endpoint plus health and certificate verification.

Run with:  uvicorn app.main:app --reload

Security posture (plan D8):
- `/mcp`, `/tools` and `/money/*` require a bearer token; the token resolves to a
  principal, and a principal may only touch its own trips.
- Requests carrying a browser `Origin` are checked against an allow-list, which
  is the MCP transport spec's DNS-rebinding mitigation.
- `/health` and `/certificate/verify` stay public: one is a liveness probe, the
  other is how a judge independently checks a signed certificate.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_lib
import json
import os
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import __version__, bookings, certificate, config, db, ledger, mcp, tools, voice_ui, voice_web, xray, xray_ui
from .errors import Unauthorized


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    db.init_db()
    if "PYTEST_CURRENT_TEST" not in os.environ:
        threading.Thread(target=voice_web.prewarm_greeting, daemon=True).start()
    yield


app = FastAPI(
    title="Voice Trip Planner",
    version=__version__,
    description="Headless MCP server for a voice-only trip planner with a double-entry budget ledger.",
    lifespan=lifespan,
)


def _denied(message: str, *, status: int = 401) -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32001, "message": message},
        },
        status_code=status,
        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
    )


def _principal_from(request: Request) -> tuple[str | None, JSONResponse | None]:
    if not config.is_auth_required():
        # Public mode still honours a real identity when one is presented: a
        # verified bearer token (judge), an explicit x-principal, or the signed
        # viewer cookie minted by /voice or /xray. Anonymous callers stay
        # unowned, which is what tools without x-principal have always done.
        explicit = request.headers.get("x-principal")
        if explicit:
            return explicit, None
        header = request.headers.get("authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            principal = config.API_TOKENS.get(token.strip())
            if principal is None:
                return None, _denied("unknown bearer token")
            return principal, None
        return _ui_cookie_principal(request), None
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None, _denied("a bearer token is required")
    principal = config.API_TOKENS.get(token.strip())
    if principal is None:
        return None, _denied("unknown bearer token")
    return principal, None


# --------------------------------------------------------------------------- #
# Signed UI capability cookie
# --------------------------------------------------------------------------- #
# The screenless orb and the judge dashboard are served as static HTML but call
# JSON endpoints of their own. A browser cannot attach a bearer token to those
# calls, so opening the page with a valid token mints a short-lived, HMAC-signed,
# HttpOnly cookie. The signature is what authenticates the caller; the cookie is
# not present for a third party that never authenticated. `Origin` / `Sec-Fetch`
# headers are deliberately not consulted for this decision.
_UI_SECRET_ENV = (os.environ.get("TRIP_UI_SECRET") or "").strip()
# A single process can use a random secret. Deployments with multiple workers must
# set TRIP_UI_SECRET so every worker can verify the same cookie.
_UI_SECRET = (
    hashlib.sha256(_UI_SECRET_ENV.encode("utf-8")).digest()
    if _UI_SECRET_ENV
    else secrets.token_bytes(32)
)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign_ui_cookie(principal: str) -> str:
    payload = json.dumps(
        {"p": principal, "exp": int(time.time()) + config.UI_COOKIE_TTL_SECONDS},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    signature = hmac.new(_UI_SECRET, payload, hashlib.sha256).digest()
    return f"{_b64e(payload)}.{_b64e(signature)}"


def _ui_cookie_principal(request: Request) -> str | None:
    raw = request.cookies.get(config.UI_COOKIE_NAME)
    if not raw or "." not in raw:
        return None
    encoded_payload, encoded_signature = raw.split(".", 1)
    try:
        payload = _b64d(encoded_payload)
        signature = _b64d(encoded_signature)
    except Exception:
        return None
    expected = hmac.new(_UI_SECRET, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        data = json.loads(payload)
    except Exception:
        return None
    if int(data.get("exp") or 0) < int(time.time()):
        return None
    principal = data.get("p")
    return principal if isinstance(principal, str) and principal else None


def _set_ui_cookie(response: Response, request: Request, principal: str) -> None:
    response.set_cookie(
        config.UI_COOKIE_NAME,
        _sign_ui_cookie(principal),
        max_age=config.UI_COOKIE_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )


def _page_principal(request: Request) -> str | None:
    """Principal for a page load: bearer header, `?token=`, or a valid cookie.

    Never raises: a page may be served without a principal, but the JSON
    endpoints it calls will then reject the request when auth is required.
    """
    header = request.headers.get("authorization")
    if header:
        principal, denial = _principal_from(request)
        if denial is None:
            return principal
        return None
    if not config.is_auth_required():
        explicit = request.headers.get("x-principal")
        if explicit:
            return explicit
        # A `?token=` capability link is how a judge opens the dashboard in
        # public mode too; it mints the same signed cookie as a bearer token.
        token = (request.query_params.get("token") or "").strip()
        if token:
            return config.API_TOKENS.get(token)
        return _ui_cookie_principal(request)
    token = (request.query_params.get("token") or "").strip()
    if token:
        return config.API_TOKENS.get(token)
    return _ui_cookie_principal(request)


def _ui_principal(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Enforce an identity for a JSON endpoint that a browser page calls."""
    if request.headers.get("authorization"):
        # An explicitly supplied bearer token wins over a page cookie.
        return _principal_from(request)
    principal = _ui_cookie_principal(request)
    if principal:
        return principal, None
    return _principal_from(request)


def _voice_principal(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Bearer token or signed UI cookie; never a client-supplied Origin header."""
    return _ui_principal(request)


def _require_ui_principal(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Judge endpoints: open only in PUBLIC_MCP mode."""
    if not config.is_auth_required():
        principal, denial = _principal_from(request)
        if principal is not None or denial is not None:
            return principal, denial
        # `?token=<bearer>` is the capability link the dashboard uses; accept it
        # on the JSON endpoints too, not just on the HTML page.
        token = (request.query_params.get("token") or "").strip()
        if token:
            principal = config.API_TOKENS.get(token)
            if principal is None:
                return None, _denied("unknown bearer token")
            return principal, None
        return None, None
    return _ui_principal(request)


def _scoped_viewer(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Identity for data-bearing views; never anonymous.

    /xray/state and /money/{trip_id} used to answer anyone with everyone's data.
    A viewer must prove who they are (page cookie, bearer token, x-principal) so
    the answer can be scoped to their own trips.
    """
    principal, denial = _require_ui_principal(request)
    if denial:
        return None, denial
    if principal is None:
        return None, _denied(
            "an identity is required to read trip data; open /xray (or /voice) first, "
            "or send x-principal",
            status=401,
        )
    return principal, None


class _BodyLimitMiddleware:
    """Pure-ASGI body cap.

    Buffering at the transport layer means a chunked body (no `Content-Length`)
    is capped too, and an oversized request never reaches JSON parsing or tool
    dispatch. A `BaseHTTPMiddleware` receive-wrapper was rejected because the
    endpoint's `except Exception` around `request.json()` swallowed the abort and
    turned it into a misleading `400`.
    """

    def __init__(self, app: Any, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                size = self.max_bytes + 1
            if size > self.max_bytes:
                await self._reject(send)
                return

        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                await self.app(scope, receive, send)
                return
            body.extend(message.get("body") or b"")
            if len(body) > self.max_bytes:
                await self._reject(send)
                return
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _reject(self, send: Any) -> None:
        payload = json.dumps(
            {"error": "request body too large", "limit_bytes": self.max_bytes}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


app.add_middleware(_BodyLimitMiddleware, max_bytes=config.MAX_BODY_BYTES)


def _check_origin(request: Request) -> JSONResponse | None:
    if not config.is_allowed_origin(request.headers.get("origin")):
        return _denied("origin not allowed", status=403)
    return None


def _check_protocol_header(request: Request) -> JSONResponse | None:
    """An advertised MCP-Protocol-Version must be one this server implements."""
    presented = (request.headers.get("mcp-protocol-version") or "").strip()
    if not presented or presented in mcp.SUPPORTED_PROTOCOL_VERSIONS:
        return None
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32000,
                "message": f"unsupported MCP-Protocol-Version: {presented}",
                "data": {"supportedVersions": list(mcp.SUPPORTED_PROTOCOL_VERSIONS)},
            },
        },
        status_code=400,
    )


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin")
    pna_requested = (
        request.method == "OPTIONS"
        and config.PUBLIC_MCP
        and (request.headers.get("access-control-request-private-network") or "").strip().lower() == "true"
    )
    if not origin or not config.is_allowed_origin(origin):
        return {"Access-Control-Allow-Private-Network": "true"} if pna_requested and not origin else {}
    allow_origin = "*" if (config.PUBLIC_MCP or "*" in config.ALLOWED_ORIGINS) else origin
    req_headers = request.headers.get("access-control-request-headers")
    allow_headers = (
        req_headers
        if req_headers and (config.PUBLIC_MCP or "*" in config.ALLOWED_ORIGINS)
        else "Content-Type, Authorization, Mcp-Session-Id, Mcp-Protocol-Version, Last-Event-Id, Accept, Cache-Control"
    )
    headers = {
        "Access-Control-Allow-Origin": allow_origin,
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": allow_headers,
        "Access-Control-Expose-Headers": "Mcp-Session-Id, Mcp-Protocol-Version",
    }
    if pna_requested:
        headers["Access-Control-Allow-Private-Network"] = "true"
    return headers


@app.middleware("http")
async def _attach_cors(request: Request, call_next: Any) -> Response:
    if request.method == "OPTIONS":
        denial = _check_origin(request)
        if denial:
            return denial
        return Response(status_code=204, headers=_cors_headers(request))
    response = await call_next(request)
    for key, value in _cors_headers(request).items():
        response.headers.setdefault(key, value)
    return response


@app.get("/health")
def health() -> dict[str, Any]:
    db.ensure_schema()
    return {
        "status": "ok",
        "version": __version__,
        "provider": config.PROVIDER_MODE,
        "currency": config.CURRENCY,
        "tools": len(tools.TOOLS),
        "ledger_ok": db.verify_ledger()["ok"],
        "auth_required": config.is_auth_required(),
        "public_mcp": config.PUBLIC_MCP,
        "protocol_versions": list(mcp.SUPPORTED_PROTOCOL_VERSIONS),
        "approval_required": True,
    }


@app.get("/tools")
def list_tools(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    _, denial = _principal_from(request)
    if denial:
        return denial
    return JSONResponse({"tools": tools.list_tools()})


@app.get("/mcp", response_model=None)
async def mcp_get_endpoint(request: Request, once: bool = False) -> JSONResponse | StreamingResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    denial = _check_protocol_header(request)
    if denial:
        return denial
    _, denial = _principal_from(request)
    if denial:
        return denial
    if "text/event-stream" in (request.headers.get("accept") or ""):
        async def keepalive() -> AsyncIterator[str]:
            yield ": connected\n\n"
            if once:
                return
            while not await request.is_disconnected():
                await asyncio.sleep(10)
                yield ": keepalive\n\n"

        return StreamingResponse(
            keepalive(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    return JSONResponse(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})["result"])


@app.delete("/mcp", response_model=None)
def mcp_delete_endpoint(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    denial = _check_protocol_header(request)
    if denial:
        return denial
    principal, denial = _principal_from(request)
    if denial:
        return denial
    session_id = (request.headers.get("mcp-session-id") or "").strip()
    if session_id:
        with _MCP_SESSIONS_LOCK:
            owner = _MCP_SESSIONS.pop(session_id, None)
        if owner is not None and owner != principal:
            return JSONResponse(
                {"error": "that MCP session belongs to a different caller"}, status_code=403
            )
    return JSONResponse({"ok": True})


# MCP session ids are issued by initialize and bound to the caller's principal.
# Without this, a session id was decorative: any caller could present any id and
# nothing was scoped by it.
_MCP_SESSIONS: dict[str, str | None] = {}
_MCP_SESSIONS_LOCK = threading.Lock()
_MCP_SESSION_LIMIT = 4096


def _remember_mcp_session(session_id: str, principal: str | None) -> None:
    with _MCP_SESSIONS_LOCK:
        if len(_MCP_SESSIONS) >= _MCP_SESSION_LIMIT:
            _MCP_SESSIONS.pop(next(iter(_MCP_SESSIONS)), None)
        _MCP_SESSIONS[session_id] = principal


@app.post("/mcp", response_model=None)
async def mcp_endpoint(request: Request) -> JSONResponse | StreamingResponse | Response:
    denial = _check_origin(request)
    if denial:
        return denial
    denial = _check_protocol_header(request)
    if denial:
        return denial
    principal, denial = _principal_from(request)
    if denial:
        return denial
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
            status_code=400,
        )
    presented = (request.headers.get("mcp-session-id") or "").strip()
    if presented:
        with _MCP_SESSIONS_LOCK:
            known = presented in _MCP_SESSIONS
            owner = _MCP_SESSIONS.get(presented)
        if not known:
            return JSONResponse(
                {"error": "unknown MCP session; call initialize again"}, status_code=404
            )
        if owner is not None and owner != principal:
            return JSONResponse(
                {"error": "that MCP session belongs to a different caller"}, status_code=403
            )
    response = mcp.handle_payload(payload, principal=principal)
    session_id = presented or None
    if not session_id and isinstance(payload, dict) and payload.get("method") == "initialize":
        session_id = f"mcp_{uuid.uuid4().hex[:16]}"
        _remember_mcp_session(session_id, principal)
    extra_headers = {"Mcp-Session-Id": session_id} if session_id else {}

    if response is None or response == []:
        return Response(status_code=202, headers=extra_headers)

    # Streamable HTTP: a client that asks for SSE may receive one event.
    if "text/event-stream" in (request.headers.get("accept") or ""):
        body = json.dumps(response, default=str)

        async def stream() -> AsyncIterator[str]:
            yield f"event: message\ndata: {body}\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **extra_headers},
        )
    return JSONResponse(response, headers=extra_headers)


async def _read_json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        body = await request.json()
    except Exception:
        return None, JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "JSON body must be an object"}, status_code=422)
    return body, None


@app.post("/certificate/verify")
async def verify_certificate(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    body, err = await _read_json_object(request)
    if err:
        return err
    assert body is not None
    try:
        payload = body["payload"]
        signature = body["signature_b64"]
    except (KeyError, TypeError):
        return JSONResponse({"error": "payload and signature_b64 are required"}, status_code=422)
    result = certificate.verify(payload, signature, body.get("public_key_pem"))
    # Same contract as the verify_certificate tool: the check succeeded even when
    # the answer is "not valid", so expose an explicit boolean and status word.
    return JSONResponse(
        {
            **result,
            "ok": result["valid"],
            "status": "valid" if result["valid"] else "invalid",
        }
    )


@app.get("/money/{trip_id}")
def money(trip_id: str, request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _scoped_viewer(request)
    if denial:
        return denial
    db.ensure_schema()
    conn = db.get_conn()
    row = conn.execute("SELECT user_id FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        return JSONResponse({"error": f"trip {trip_id} does not exist"}, status_code=404)
    if row["user_id"] != principal:
        try:
            raise Unauthorized("that trip belongs to a different traveler", trip_id=trip_id)
        except Unauthorized as exc:
            return JSONResponse(exc.to_payload(), status_code=403)
    held_rows = conn.execute(
        "SELECT hold_expires_at FROM bookings WHERE trip_id = ? AND status = 'held' AND hold_expires_at IS NOT NULL",
        (trip_id,),
    ).fetchall()
    if any(db.is_expired(held["hold_expires_at"]) for held in held_rows):
        with db.transaction() as tx:
            bookings.expire_holds(tx, trip_id)
    return JSONResponse(ledger.describe(conn, trip_id))


@app.get("/", response_model=None)
def index(request: Request) -> JSONResponse | HTMLResponse:
    accept = (request.headers.get("accept") or "").lower()
    if "text/html" in accept and "application/json" not in accept.split(",")[0]:
        base = html_lib.escape(str(request.base_url).rstrip("/"))
        auth_badge = "PUBLIC OPEN MCP (NO LOGIN / NO TOKEN)" if not config.is_auth_required() else "BEARER TOKEN REQUIRED"
        auth_color = "#10b981" if not config.is_auth_required() else "#f59e0b"
        html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Voice Trip Planner — MCP Server</title>
<style>
  body{{margin:0;background:#080c14;color:#e6edf7;font-family:system-ui,-apple-system,sans-serif;display:grid;place-items:center;min-height:100vh;padding:20px}}
  .card{{max-width:680px;width:100%;background:#0f1624;border:1px solid #22304a;border-radius:16px;padding:28px}}
  h1{{margin:0 0 8px;font-size:22px}} p{{color:#8b9bb4;line-height:1.55}}
  .badge{{display:inline-block;padding:4px 10px;border-radius:999px;font-size:11px;font-weight:700;letter-spacing:.6px;border:1px solid {auth_color};color:{auth_color};margin-bottom:14px}}
  .box{{background:#141d2f;border:1px solid #22304a;border-radius:10px;padding:12px 14px;font-family:ui-monospace,monospace;font-size:13px;word-break:break-all;margin:12px 0}}
  .btns{{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}}
  a.btn{{text-decoration:none;padding:10px 16px;border-radius:9px;font-weight:700;font-size:14px}}
  .primary{{background:#10b981;color:#052217}} .sec{{background:#141d2f;color:#e6edf7;border:1px solid #22304a}}
</style></head><body><div class="card">
  <span class="badge">{auth_badge}</span>
  <h1>Voice Trip Planner — Headless Financial MCP</h1>
  <p>Zero traveler UI by design. Connect any Streamable HTTP MCP assistant (Claude, ChatGPT, MCP Inspector) directly to the endpoint below:</p>
  <div class="box">{base}/mcp</div>
  <div class="btns">
    <a class="btn primary" href="/voice">Open Voice Orb (Gemini Live UI)</a>
    <a class="btn sec" href="/xray">Open Live Judge Audit X-Ray</a>
    <a class="btn sec" href="/health">Health &amp; Ledger Check</a>
    <a class="btn sec" href="/tools">Inspect Tool Schemas</a>
  </div>
</div></body></html>"""
        return HTMLResponse(html)

    return JSONResponse(
        {
            "name": "voice-trip-planner",
            "version": __version__,
            "mcp_endpoint": "/mcp",
            "tools": "/tools",
            "health": "/health",
            "voice_ui": "/voice",
            "xray_dashboard": "/xray",
            "public_mcp": config.PUBLIC_MCP,
            "auth_required": config.is_auth_required(),
            "note": "POST JSON-RPC 2.0 to /mcp. No traveler UI by design; /xray is read-only for judges.",
            "auth": "none (public MCP mode)" if not config.is_auth_required() else "Authorization: Bearer <token>",
        }
    )


@app.get("/xray", response_model=None)
def xray_page(request: Request) -> HTMLResponse | JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    if not config.XRAY_ENABLED:
        return JSONResponse({"error": "xray dashboard disabled"}, status_code=404)
    response = HTMLResponse(xray_ui.XRAY_HTML)
    principal = _page_principal(request)
    if principal is None and not config.is_auth_required():
        # Each anonymous viewer gets its own id, so the dashboard it then loads
        # shows their trips rather than every other traveller's.
        principal = f"anon_{uuid.uuid4().hex[:12]}"
    if principal:
        _set_ui_cookie(response, request, principal)
    return response


@app.get("/xray/state", response_model=None)
def xray_state(request: Request, trip_id: str | None = None) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    if not config.XRAY_ENABLED:
        return JSONResponse({"error": "xray dashboard disabled"}, status_code=404)
    principal, denial = _scoped_viewer(request)
    if denial:
        return denial
    return JSONResponse(xray.snapshot(trip_id=trip_id, principal=principal))


@app.post("/xray/transcript", response_model=None)
async def xray_transcript(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _scoped_viewer(request)
    if denial:
        return denial
    if not config.XRAY_ENABLED:
        return JSONResponse({"error": "xray dashboard disabled"}, status_code=404)
    body, err = await _read_json_object(request)
    if err:
        return err
    assert body is not None
    speaker = str(body.get("speaker") or "Traveler")[:24]
    text = str(body.get("text") or "").strip()[:1000]
    trip_id = body.get("trip_id")
    if text:
        db.audit("voice.turn", trip_id=trip_id, speaker=speaker, text=text)
    return JSONResponse({"ok": True})


@app.get("/xray/stream", response_model=None)
async def xray_stream(
    request: Request, trip_id: str | None = None, once: bool = False
) -> StreamingResponse | JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    if not config.XRAY_ENABLED:
        return JSONResponse({"error": "xray dashboard disabled"}, status_code=404)
    principal, denial = _scoped_viewer(request)
    if denial:
        return denial

    async def events() -> AsyncIterator[str]:
        last_fp = ""
        ticks = 0
        while True:
            if await request.is_disconnected():
                break
            snap = await asyncio.to_thread(xray.snapshot, trip_id=trip_id, principal=principal)
            fp = xray.fingerprint(snap)
            if fp != last_fp:
                last_fp = fp
                yield f"event: state\ndata: {json.dumps(snap, default=str)}\n\n"
                if once:
                    break
            elif ticks % 20 == 0:
                yield ": keepalive\n\n"
            ticks += 1
            await asyncio.sleep(0.25)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/voice", response_model=None)
def voice_page(request: Request) -> HTMLResponse | JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    response = HTMLResponse(
        voice_ui.VOICE_HTML,
        # The orb is one mutable page; never let a browser keep an older script.
        headers={"Cache-Control": "no-store, max-age=0"},
    )
    # Open the page with `?token=<bearer>` once; the signed HttpOnly cookie then
    # authorises the orb's own /voice/* calls without a login screen.
    principal = _page_principal(request)
    if principal is None and not config.is_auth_required():
        # Bind the orb to a stable browser id so the trips it creates belong to
        # the same viewer who later opens /xray in this browser.
        principal = f"anon_{uuid.uuid4().hex[:12]}"
    if principal:
        _set_ui_cookie(response, request, principal)
    return response


@app.post("/voice/session", response_model=None)
def voice_create_session(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _voice_principal(request)
    if denial:
        return denial
    db.ensure_schema()
    return JSONResponse(voice_web.create_session(principal=principal))


@app.delete("/voice/session/{session_id}", response_model=None)
def voice_delete_session(session_id: str, request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _voice_principal(request)
    if denial:
        return denial
    deleted = voice_web.delete_session(session_id, principal=principal)
    if not deleted:
        return JSONResponse({"error": "voice session not found"}, status_code=404)
    return JSONResponse({"ok": True})


@app.post("/voice/turn", response_model=None)
async def voice_turn(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _voice_principal(request)
    if denial:
        return denial
    body, err = await _read_json_object(request)
    if err:
        return err
    assert body is not None
    session_id = str(body.get("session_id") or "").strip()
    if not session_id:
        return JSONResponse({"error": "session_id is required"}, status_code=422)
    audio_b64 = body.get("audio_b64")
    text = body.get("text")
    try:
        out = await asyncio.to_thread(
            voice_web.process_turn,
            session_id,
            audio_b64=str(audio_b64) if audio_b64 else None,
            text=str(text) if text else None,
            principal=principal,
        )
    except KeyError:
        return JSONResponse({"error": "voice session not found"}, status_code=404)
    return JSONResponse(out)


@app.post("/voice/tts", response_model=None)
async def voice_tts(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    _, denial = _voice_principal(request)
    if denial:
        return denial
    body, err = await _read_json_object(request)
    if err:
        return err
    assert body is not None
    text = str(body.get("text") or "").strip()
    if not text:
        return JSONResponse({"audio_b64": None, "fallback": "speech_synthesis", "reason": "empty_text"})
    out = await asyncio.to_thread(voice_web.synthesize_tts_chunk, text)
    return JSONResponse(out)
