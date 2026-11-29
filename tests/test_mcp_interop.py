"""Interoperability: an independent, standards-compatible MCP client must work.

This runs the official `mcp` SDK client against a real uvicorn process, not our
own JSON-RPC helpers. That is the difference between "my client and server agree"
and "the protocol is implemented".
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base: str, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            response = httpx.get(f"{base}/health", timeout=1.0)
            if response.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001 - server may still be starting
            last = exc
        time.sleep(0.2)
    raise RuntimeError(f"server never became healthy: {last}")


async def _exercise(url: str) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with streamable_http_client(url) as streams:
        if isinstance(streams, tuple):
            read, write = streams[0], streams[1]
        else:  # pragma: no cover - shape depends on SDK build
            read, write = streams.read, streams.write
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            listed = await session.list_tools()
            created = await session.call_tool(
                "create_trip",
                {
                    "user_id": "traveler",
                    "origin": "Delhi",
                    "destination": "Mumbai",
                    "start_date": "2026-05-01",
                    "end_date": "2026-05-04",
                    "budget_rupees": "40000",
                },
            )
            failed = await session.call_tool("get_trip", {"trip_id": "trip_does_not_exist"})

            def flag(result):
                value = getattr(result, "is_error", None)
                return getattr(result, "isError", value)

            return {
                "protocol_version": getattr(init, "protocolVersion", None)
                or getattr(init, "protocol_version", None),
                "tools": sorted(tool.name for tool in listed.tools),
                "created_is_error": flag(created),
                "created": getattr(created, "structuredContent", None)
                or getattr(created, "structured_content", None),
                "failed_is_error": flag(failed),
                "failed": getattr(failed, "structuredContent", None)
                or getattr(failed, "structured_content", None),
            }


def test_official_sdk_client_discovers_and_calls_tools(env):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    process_env = {
        **os.environ,
        "TRIP_DB": str(env / "interop.db"),
        "TRIP_DATA_DIR": str(env / "data"),
        "TRIP_KEYS_DIR": str(env / "keys"),
        "TRIP_AUTH_REQUIRED": "0",
        "PYTHONPATH": str(ROOT),
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT),
        env=process_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    logs = ""
    try:
        _wait_for_health(base)
        result = asyncio.run(_exercise(f"{base}/mcp"))
    finally:
        process.terminate()
        try:
            logs = process.communicate(timeout=15)[0] or ""
        except subprocess.TimeoutExpired:  # pragma: no cover
            process.kill()
            logs = process.communicate()[0] or ""

    assert result["protocol_version"], logs
    assert "request_approval" in result["tools"], logs
    assert "export_certificate" in result["tools"], logs
    assert result["created_is_error"] is False, logs
    assert result["created"]["money"]["initial_budget_paise"] == 4_000_000, logs
    assert result["failed_is_error"] is True, logs
    assert result["failed"]["code"] == "NotFound", logs
