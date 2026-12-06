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
import html as html_lib
import json
import os
import threading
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
        explicit = request.headers.get("x-principal")
        return (explicit if explicit else None), None
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None, _denied("a bearer token is required")
    principal = config.API_TOKENS.get(token.strip())
    if principal is None:
        return None, _denied("unknown bearer token")
    return principal, None


def _is_same_origin_ui(request: Request) -> bool:
    """True for a fetch() issued by a page this server is serving.

    The `/voice` orb is served by this app but has no login screen, so a browser
    cannot attach a bearer token to its calls. A same-origin call is therefore
    trusted exactly like the page itself; every other caller still needs a token,
    and cross-origin pages are already rejected by `_check_origin`.
    """
    if (request.headers.get("sec-fetch-site") or "").strip().lower() == "same-origin":
        return True
    origin = (request.headers.get("origin") or "").strip().rstrip("/").lower()
    host = (request.headers.get("host") or "").strip().lower()
    if not origin or not host:
        return False
    return origin in (f"http://{host}", f"https://{host}")


def _voice_principal(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Bearer token if given, otherwise the implicit principal of the browser UI."""
    principal, denial = _principal_from(request)
    if denial is None or _is_same_origin_ui(request):
        return principal, None
    return principal, denial


def _check_origin(request: Request) -> JSONResponse | None:
    if not config.is_allowed_origin(request.headers.get("origin")):
        return _denied("origin not allowed", status=403)
    return None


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
    _, denial = _principal_from(request)
    if denial:
        return denial
    return JSONResponse({"ok": True})


@app.post("/mcp", response_model=None)
async def mcp_endpoint(request: Request) -> JSONResponse | StreamingResponse | Response:
    denial = _check_origin(request)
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
    response = mcp.handle_payload(payload, principal=principal)
    session_id = request.headers.get("mcp-session-id")
    if not session_id and isinstance(payload, dict) and payload.get("method") == "initialize":
        session_id = f"mcp_{uuid.uuid4().hex[:16]}"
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
    return JSONResponse(result)


@app.get("/money/{trip_id}")
def money(trip_id: str, request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    principal, denial = _principal_from(request)
    if denial:
        return denial
    db.ensure_schema()
    conn = db.get_conn()
    row = conn.execute("SELECT user_id FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if row is None:
        return JSONResponse({"error": f"trip {trip_id} does not exist"}, status_code=404)
    if principal is not None and row["user_id"] != principal:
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
    return HTMLResponse(xray_ui.XRAY_HTML)


@app.get("/xray/state", response_model=None)
def xray_state(request: Request, trip_id: str | None = None) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    if not config.XRAY_ENABLED:
        return JSONResponse({"error": "xray dashboard disabled"}, status_code=404)
    return JSONResponse(xray.snapshot(trip_id=trip_id))


@app.post("/xray/transcript", response_model=None)
async def xray_transcript(request: Request) -> JSONResponse:
    denial = _check_origin(request)
    if denial:
        return denial
    _, denial = _principal_from(request)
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

    async def events() -> AsyncIterator[str]:
        last_fp = ""
        ticks = 0
        while True:
            if await request.is_disconnected():
                break
            snap = await asyncio.to_thread(xray.snapshot, trip_id=trip_id)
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
    return HTMLResponse(voice_ui.VOICE_HTML)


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
        return JSONResponse({"audio_b64": None, "fallback": "speech_synthesis"})
    out = await asyncio.to_thread(voice_web.synthesize_tts_chunk, text)
    return JSONResponse(out)
