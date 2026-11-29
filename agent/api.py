"""Two ways to reach the tools: over MCP/HTTP, or in-process for demos and tests.

The agent only ever sees `call(name, **arguments)` and a structured error. That
keeps the conversation logic identical whether it is talking to a live server or
running inside the test process.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from app import tools
from app.errors import ToolError


class AgentToolError(Exception):
    """A tool refused. Carries the same code and message the server speaks."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.hint = hint


class HttpApi:
    """MCP over JSON-RPC 2.0. Bearer auth, one tool call per request."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        token: str = "dev-token",
        user: str = "traveler",
        timeout: float = 30.0,
    ) -> None:
        self.endpoint = base_url.rstrip("/") + "/mcp"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.user = user
        self.timeout = timeout
        self._id = 0
        self._initialized = False

    def _next_id(self) -> int:
        self._id += 1
        return self._id

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        if params is not None:
            payload["params"] = params
        response = httpx.post(
            self.endpoint, json=payload, headers=self.headers, timeout=self.timeout
        )
        if response.status_code == 401:
            raise AgentToolError("Unauthorized", "the server rejected the bearer token")
        if response.status_code == 403:
            raise AgentToolError("Forbidden", "the server rejected this origin")
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise AgentToolError(
                "ProtocolError",
                f"server returned HTTP {response.status_code} with non-JSON body",
            ) from exc
        if not isinstance(data, dict):
            raise AgentToolError("ProtocolError", "invalid JSON-RPC response from server")
        if response.status_code >= 400 and "error" not in data:
            raise AgentToolError("ProtocolError", f"server returned HTTP {response.status_code}")
        if "error" in data:
            err = data["error"] if isinstance(data["error"], dict) else {}
            raise AgentToolError("ProtocolError", str(err.get("message", "protocol error")))
        if "result" not in data:
            raise AgentToolError("ProtocolError", "JSON-RPC response missing result")
        return data["result"]

    def initialize(self) -> dict[str, Any]:
        if not self._initialized:
            self.rpc("initialize", {"protocolVersion": "2025-11-25"})
            self._initialized = True
        return {"ok": True}

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        result = self.rpc("tools/list")
        return list(result.get("tools") or [])

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        self.initialize()
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            payload = result.get("structuredContent") or {}
            raise AgentToolError(
                payload.get("code", "ToolError"),
                payload.get("message", "the tool failed"),
                payload.get("details"),
                payload.get("hint"),
            )
        return result.get("structuredContent") or {}

    def record_transcript(self, speaker: str, text: str, trip_id: str | None = None) -> None:
        """Best-effort live transcript push for the Judge X-Ray dashboard."""
        try:
            url = self.endpoint[:-4] + "/xray/transcript"
            httpx.post(
                url,
                json={"speaker": speaker, "text": text, "trip_id": trip_id},
                headers=self.headers,
                timeout=1.5,
            )
        except Exception:
            pass


class InProcessApi:
    """Direct tool access for tests and the offline demo. No wire, same handlers."""

    def __init__(self, user: str = "anna") -> None:
        self.user = user

    def initialize(self) -> dict[str, Any]:
        return {"ok": True}

    def list_tools(self) -> list[dict[str, Any]]:
        return tools.list_tools()

    def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        try:
            return tools.call_tool(name, arguments)
        except ToolError as exc:
            raise AgentToolError(exc.code, exc.message, exc.details, exc.hint) from exc

    def record_transcript(self, speaker: str, text: str, trip_id: str | None = None) -> None:
        return None
