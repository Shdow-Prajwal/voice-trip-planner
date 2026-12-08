"""LLM-backed conversational brain that drives the MCP server over tool calling.

Unlike the rule-based `agent.brain.Brain`, `LLMBrain` understands arbitrary
natural language, follow-up questions, comparisons, and unexpected judge queries
while remaining 100% bound to the MCP server's financial invariants:

- Every tool schema is discovered dynamically from `api.list_tools()`.
- Every money-moving action still requires a server-issued `approval_token`
  from `request_approval`.
- Every price, shortfall, penalty, and reconciliation statement comes from tool
  responses — the LLM cannot invent balances or bypass the ledger.

Supports Google Gemini REST (`GEMINI_API_KEY` / `GOOGLE_API_KEY`) and
OpenRouter / OpenAI-compatible chat completions (`OPENROUTER_API_KEY` /
`OPENAI_API_KEY`) using `httpx` directly so there are no extra SDK conflicts.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

import httpx

from .api import AgentToolError

PROMPT_PATH = Path(__file__).resolve().parent.parent / "demo" / "agent_system_prompt.md"
DEFAULT_DOTENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def load_dotenv(path: Path | None = None) -> int:
    """Populate os.environ from a local `.env` file without overwriting existing keys."""
    env_file = path or DEFAULT_DOTENV_PATH
    if not env_file.exists():
        return 0
    loaded = 0
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded

# Model choice is driven by measured latency, not headline capability: a voice turn
# pays this cost once per tool round-trip, so a nominally "better" flagship model that
# takes 20-40s is unusable here. The low-latency aliases below answer in 1-3s.
DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-120b",
    "gemini": "gemini-flash-lite-latest",
    "openrouter": "google/gemini-3.8-flash",
    "openai": "gpt-4o-mini",
    "ollama": "qwen2.5:7b",
}

FALLBACK_MODELS: dict[str, tuple[str, ...]] = {
    "groq": (
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
        "openai/gpt-oss-20b",
    ),
    "gemini": (
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-flash-latest",
    ),
    "openrouter": (
        "google/gemini-3.8-flash",
        "google/gemini-3.7-flash",
        "google/gemini-3.5-flash",
        "google/gemini-2.5-flash",
    ),
    "openai": ("gpt-4o-mini",),
    "ollama": (
        "qwen2.5:7b",
        "qwen3:8b",
    ),
}

RETRIABLE_STATUS_CODES = {404, 413, 429, 500, 502, 503, 504}

DEFAULT_URLS = {
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "openai": "https://api.openai.com/v1/chat/completions",
    "ollama": "http://127.0.0.1:11434/v1/chat/completions",
}

ToolTraceCallback = Callable[[str, dict[str, Any], dict[str, Any], bool], None]


class LLMConfigError(RuntimeError):
    """Raised when no usable LLM API key or configuration is available."""


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    api_key: str
    model: str
    base_url: str | None = None


def resolve_llm_config(
    *,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> LLMConfig:
    """Pick an LLM backend from explicit arguments or environment variables."""
    requested = (provider or os.environ.get("TRIP_LLM_PROVIDER") or "auto").strip().lower()
    chosen_model = (model or os.environ.get("TRIP_LLM_MODEL") or "").strip()
    chosen_url = (base_url or os.environ.get("TRIP_LLM_BASE_URL") or "").strip() or None

    groq_key = api_key or os.environ.get("GROQ_API_KEY")
    gemini_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    openrouter_key = api_key or os.environ.get("OPENROUTER_API_KEY")
    openai_key = api_key or os.environ.get("OPENAI_API_KEY")
    ollama_model = (os.environ.get("OLLAMA_MODEL") or "").strip()
    ollama_url = (os.environ.get("OLLAMA_BASE_URL") or "").strip()

    if requested == "auto":
        if groq_key:
            requested = "groq"
        elif gemini_key:
            requested = "gemini"
        elif openrouter_key:
            requested = "openrouter"
        elif openai_key:
            requested = "openai"
        elif ollama_model or ollama_url:
            requested = "ollama"
        else:
            raise LLMConfigError(
                "No LLM API key found. Set GROQ_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY, or TRIP_LLM_PROVIDER=ollama."
            )

    if requested == "groq":
        if not groq_key:
            raise LLMConfigError("GROQ_API_KEY is required for provider='groq'.")
        return LLMConfig(
            provider="groq",
            api_key=groq_key,
            model=chosen_model or DEFAULT_MODELS["groq"],
            base_url=chosen_url or DEFAULT_URLS["groq"],
        )
    if requested == "gemini":
        if not gemini_key:
            raise LLMConfigError("GEMINI_API_KEY or GOOGLE_API_KEY is required for provider='gemini'.")
        return LLMConfig(
            provider="gemini",
            api_key=gemini_key,
            model=chosen_model or DEFAULT_MODELS["gemini"],
            base_url=chosen_url,
        )
    if requested in ("openrouter", "openai"):
        key = openrouter_key if requested == "openrouter" else openai_key
        if not key:
            env_name = "OPENROUTER_API_KEY" if requested == "openrouter" else "OPENAI_API_KEY"
            raise LLMConfigError(f"{env_name} is required for provider={requested!r}.")
        return LLMConfig(
            provider=requested,
            api_key=key,
            model=chosen_model or DEFAULT_MODELS[requested],
            base_url=chosen_url or DEFAULT_URLS[requested],
        )
    if requested == "ollama":
        return LLMConfig(
            provider="ollama",
            api_key=api_key or os.environ.get("OLLAMA_API_KEY") or "ollama",
            model=chosen_model or ollama_model or DEFAULT_MODELS["ollama"],
            base_url=chosen_url or ollama_url or DEFAULT_URLS["ollama"],
        )
    raise LLMConfigError(
        f"Unsupported LLM provider {requested!r}; choose auto, groq, gemini, openrouter, openai, or ollama."
    )


def load_system_prompt(*, user_id: str, today: date) -> str:
    """Build the runtime system prompt from demo/agent_system_prompt.md."""
    base = PROMPT_PATH.read_text(encoding="utf-8").strip() if PROMPT_PATH.exists() else ""
    runtime = (
        "\n\n## Runtime session context\n"
        f"- Today's date is {today.isoformat()} ({today.strftime('%A')}). "
        "Resolve spoken dates like 'December 20' to the next upcoming ISO date (YYYY-MM-DD). "
        "NEVER invent, guess, or default travel dates or cities if the traveler has not spoken them yet.\n"
        f"- The authenticated traveler `user_id` for `create_trip` is `{user_id}`.\n"
        "- Available cities include 59 domestic and international hubs (Delhi, Mumbai, Goa, "
        "Bengaluru, Jaipur, Udaipur, Jodhpur, Jaisalmer, Kochi, Hyderabad, Chennai, Kolkata, "
        "Pune, Ahmedabad, Varanasi, Amritsar, Chandigarh, Srinagar, Leh, Manali, Shimla, "
        "Darjeeling, Port Blair, Guwahati, Lucknow, Agra, Indore, Puducherry, Ayodhya, Mysuru, "
        "Dubai, Abu Dhabi, Singapore, Bangkok, Bali, Tokyo, London, Paris, New York). "
        "(Note: DEL->BLR intentionally has no direct flights to demonstrate graceful NoResults handling.)\n"
        "- Keep responses concise, natural, and purely plain spoken English (no markdown bold, "
        "no bullet lists, no code ticks, no emojis) because replies are read aloud by TTS.\n"
        "- When `request_approval` returns a `phrase` and `approval_token`, read the phrase "
        "faithfully and WAIT for the traveler's explicit confirmation before calling the "
        "money-moving tool in a subsequent turn.\n"
        "- Never claim a receipt was emailed; `export_certificate` saves a local JSON file."
    )
    return base + runtime


def load_compact_system_prompt(*, user_id: str, today: date) -> str:
    """Concise prompt for tight-TPM OpenAI-compatible tiers like Groq."""
    return (
        "You are a screenless voice travel assistant using MCP tools. Speak plain short English sentences, "
        "no markdown/bullets/emojis, amounts in rupees (not paise).\n"
        f"Today: {today.isoformat()} ({today.strftime('%A')}). user_id for create_trip: `{user_id}`.\n"
        "Rules:\n"
        "1. NEVER invent or default missing origin, destination, dates, or budget; ask one question at a time until spoken.\n"
        "2. Resolve spoken dates (e.g. 'December 20') to next upcoming YYYY-MM-DD.\n"
        "3. Never state prices or balances not returned by tools. Always search before holding/booking to get quote_id.\n"
        "4. Present 2-3 numbered options (Option 1, Option 2, Option 3) for flights and hotels using tool explanations. "
        "Warn when `capacity_remaining` <= 2 ('only N left') and prompt to hold/confirm.\n"
        "5. Hold vs Confirm: If user says hold and show hotels first, call hold_flight WITHOUT request_approval, then search_hotels. "
        "When confirming or resuming, check `get_itinerary` instead of asking to rebook; if a quote/hold expired, auto-re-search for a fresh quote_id. "
        "After update_budget, immediately re-search hotels/flights instead of revisiting an older hold.\n"
        "6. Money safety: Call request_approval first, read back its exact `phrase`, wait for clear yes, then pass `approval_token` "
        "(and spoken `voice_pin` if `requires_pin: true`, never guess PIN). Use change_flight/change_hotel for swaps, "
        "get_itinerary + issue_certificate + export_certificate when wrapping up (never claim email sent)."
    )


_PRE_TRIP_TOOLS = frozenset(
    {"create_trip", "search_flights", "search_hotels", "search_activities", "recommend_trip_packages"}
)
_IN_TRIP_TOOLS = _PRE_TRIP_TOOLS | frozenset(
    {
        "get_trip",
        "hold_flight",
        "hold_hotel",
        "book_activity",
        "request_approval",
        "confirm_flight",
        "confirm_hotel",
        "cancel_flight",
        "cancel_hotel",
        "cancel_activity",
        "change_flight",
        "change_hotel",
        "update_budget",
        "get_budget",
        "get_itinerary",
        "get_ledger",
        "issue_certificate",
        "export_certificate",
        "simulate_disruption",
        "solve_disruption_salvage",
        "execute_salvage_plan",
        "set_voice_pin",
    }
)


def _minimize_json_schema(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_minimize_json_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in ("additionalProperties", "description", "title", "default"):
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {k: _minimize_json_schema(v) for k, v in value.items()}
        elif isinstance(value, (dict, list)):
            out[key] = _minimize_json_schema(value)
        else:
            out[key] = value
    return out


def _compact_tool_result(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("isError"):
        return result
    if name in ("search_flights", "search_hotels", "search_activities") and "ranked" in result:
        keep_keys = (
            "item_id",
            "quote_id",
            "name",
            "airline",
            "number",
            "origin",
            "destination",
            "depart_at",
            "arrive_at",
            "price",
            "rating",
            "area",
            "nights",
            "capacity_remaining",
        )
        ranked = [
            {k: item[k] for k in keep_keys if k in item}
            for item in (result.get("ranked") or [])[:4]
            if isinstance(item, dict)
        ]
        rec = result.get("recommended")
        rec_short = {k: rec[k] for k in keep_keys if isinstance(rec, dict) and k in rec} if rec else None
        out = {
            "count": result.get("count", len(ranked)),
            "recommended": rec_short,
            "ranked": ranked,
            "explanation": result.get("explanation"),
        }
        if result.get("warnings"):
            out["warnings"] = result["warnings"]
        return out
    return result


def sanitize_schema_for_gemini(schema: Any) -> Any:
    """Convert standard JSON Schema into the subset Gemini's REST API accepts."""
    if isinstance(schema, list):
        return [sanitize_schema_for_gemini(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "additionalProperties":
            continue
        if key == "type" and isinstance(value, list):
            non_null = [t for t in value if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            continue
        if key == "properties" and isinstance(value, dict):
            out["properties"] = {k: sanitize_schema_for_gemini(v) for k, v in value.items()}
            continue
        if key == "items":
            out["items"] = sanitize_schema_for_gemini(value)
            continue
        if key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            branches = [sanitize_schema_for_gemini(branch) for branch in value]
            non_null_branches = [
                b for b in branches if not (isinstance(b, dict) and b.get("type") == "null" and len(b) == 1)
            ]
            if key in ("anyOf", "oneOf") and len(non_null_branches) == 1 and isinstance(non_null_branches[0], dict):
                for b_key, b_val in non_null_branches[0].items():
                    out.setdefault(b_key, b_val)
            elif non_null_branches:
                out[key] = non_null_branches
            continue
        out[key] = sanitize_schema_for_gemini(value) if isinstance(value, (dict, list)) else value
    if out.get("type") == "object" and not out.get("properties") and (
        "properties" not in schema or bool(out.get("required"))
    ):
        desc = str(out.get("description") or "").lower()
        if "flight_preference" in desc or "min_hotel_rating" in desc:
            out["properties"] = {
                "flight_preference": {"type": "string", "description": "morning, cheapest, fastest, or balanced"},
                "min_hotel_rating": {"type": "integer", "description": "Minimum star rating (1-5)"},
            }
        elif out.get("required"):
            out["properties"] = {str(req): {"type": "string"} for req in out["required"]}
        else:
            out["properties"] = {"certificate_id": {"type": "string"}}
    return out


def clean_for_speech(text: str) -> str:
    """Strip stray thinking tags or markdown formatting so replies read cleanly aloud."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.+?)__", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-*•]\s+", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*#{1,6}\s+", "", cleaned)
    cleaned = re.sub(r"\s*\n+\s*", " ", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _extract_api_error(response: httpx.Response) -> str:
    try:
        err = response.json().get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if err:
            return str(err)
    except Exception:
        pass
    return response.text[:200].strip()


class LLMBrain:
    """Conversational LLM agent that drives MCP tools and stays bound to server state."""

    def __init__(
        self,
        api: Any,
        *,
        today: date | None = None,
        provider: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        max_tool_rounds: int = 10,
        timeout: float = 20.0,
        http_client: httpx.Client | None = None,
        on_tool_call: ToolTraceCallback | None = None,
    ) -> None:
        self.api = api
        self.today = today or date.today()
        self.user = getattr(api, "user", "traveler")
        self.config = resolve_llm_config(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        self._active_model = self.config.model
        self.max_tool_rounds = max_tool_rounds
        effective_timeout = 60.0 if (self.config.provider == "ollama" and timeout == 20.0) else timeout
        self.timeout = effective_timeout
        self._client = http_client or httpx.Client(timeout=effective_timeout)
        self._owns_client = http_client is None
        self.on_tool_call = on_tool_call

        self.trip_id: str | None = None
        self.pending: dict[str, Any] | None = None
        self._server_direct_phrase: str | None = None
        if self.config.provider in ("groq", "ollama"):
            self.system_prompt = load_compact_system_prompt(user_id=self.user, today=self.today)
        else:
            self.system_prompt = load_system_prompt(user_id=self.user, today=self.today)
        self._tools: list[dict[str, Any]] | None = None
        # Conversation histories kept in provider-native shape for exact round-tripping.
        self._openai_messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt}
        ]
        self._gemini_contents: list[dict[str, Any]] = []

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _discover_tools(self) -> list[dict[str, Any]]:
        if self._tools is None:
            if hasattr(self.api, "list_tools"):
                self._tools = self.api.list_tools()
            else:
                from app import tools as app_tools

                self._tools = app_tools.list_tools()
        return self._tools

    def _invoke_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        args = dict(arguments or {})
        if name == "create_trip" and not args.get("user_id"):
            args["user_id"] = self.user
        try:
            result = self.api.call(name, **args)
            if name == "reset_demo_data":
                self.trip_id = None
                self.pending = None
                self._server_direct_phrase = None
            elif name == "create_trip" and result.get("trip_id"):
                self.trip_id = str(result["trip_id"])
            if name == "request_approval" and result.get("approval_token"):
                self.pending = {
                    "action": result.get("action"),
                    "target": result.get("target_id"),
                    "token": result.get("approval_token"),
                    "phrase": result.get("phrase"),
                }
                self._server_direct_phrase = str(result.get("phrase") or "") or None
            elif name.startswith(("confirm_", "cancel_", "change_")) or name in ("book_activity", "execute_salvage_plan"):
                self.pending = None
                self._server_direct_phrase = None
            if self.on_tool_call:
                self.on_tool_call(name, args, result, False)
            return result, False
        except AgentToolError as exc:
            error_payload: dict[str, Any] = {
                "isError": True,
                "code": exc.code,
                "message": exc.message,
            }
            if exc.hint:
                error_payload["hint"] = exc.hint
            if exc.details:
                error_payload["details"] = exc.details
            if self.on_tool_call:
                self.on_tool_call(name, args, error_payload, True)
            return error_payload, True
        except Exception as exc:  # noqa: BLE001 - keep turn alive and tell the model
            error_payload = {"isError": True, "code": "InternalError", "message": str(exc)}
            if self.on_tool_call:
                self.on_tool_call(name, args, error_payload, True)
            return error_payload, True

    def _finalize_spoken_reply(self, raw_text: str) -> str:
        """Enforce server-direct verbatim readback whenever an approval token is pending."""
        reply = clean_for_speech(raw_text)
        if self.pending and self._server_direct_phrase:
            direct = clean_for_speech(self._server_direct_phrase)
            if direct and direct not in reply:
                return direct
        return reply or "Done."

    def _rollback_openai(self) -> None:
        """Drop a failed turn's model frames but keep the traveler's own words."""
        for index in range(len(self._openai_messages) - 1, 0, -1):
            if self._openai_messages[index].get("role") == "user":
                del self._openai_messages[index + 1:]
                return
        del self._openai_messages[1:]

    def _rollback_gemini(self) -> None:
        """Drop a failed turn's model frames but keep the traveler's own words.

        Tool results are also `user` turns, so the utterance is the last user turn
        that carries spoken text, not merely the last one in the list.
        """
        for index in range(len(self._gemini_contents) - 1, -1, -1):
            entry = self._gemini_contents[index]
            if entry.get("role") == "user" and any(
                "text" in part for part in entry.get("parts") or []
            ):
                del self._gemini_contents[index + 1:]
                return
        self._gemini_contents.clear()

    def turn(self, utterance: str) -> str:
        text = utterance.strip()
        if not text:
            return "I'm listening."
        # Enforce verbatim server-direct readback ONLY on turns that invoke request_approval.
        self._server_direct_phrase = None
        if self.config.provider == "gemini":
            return self._turn_gemini(text)
        return self._turn_openai(text)

    # ------------------------------------------------------------------ #
    # OpenRouter / OpenAI chat-completions tool loop
    # ------------------------------------------------------------------ #

    def _openai_tools_payload(self) -> list[dict[str, Any]]:
        if self.config.provider in ("groq", "ollama"):
            allowed = _IN_TRIP_TOOLS if self.trip_id else _PRE_TRIP_TOOLS
            return [
                {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": str(spec["description"]).split(".")[0][:55],
                        "parameters": _minimize_json_schema(spec["inputSchema"]),
                    },
                }
                for spec in self._discover_tools()
                if spec["name"] in allowed
            ]
        return [
            {
                "type": "function",
                "function": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "parameters": spec["inputSchema"],
                },
            }
            for spec in self._discover_tools()
        ]

    def _trim_openai_history(self, *, max_chars: int = 12000) -> None:
        """Keep system message + most recent complete exchanges within tight TPM budgets."""
        while len(self._openai_messages) > 3 and sum(
            len(json.dumps(m, default=str)) for m in self._openai_messages
        ) > max_chars:
            # Find the second user message index so we never leave orphan assistant/tool frames.
            next_user = next(
                (i for i in range(2, len(self._openai_messages)) if self._openai_messages[i].get("role") == "user"),
                None,
            )
            if next_user is None:
                break
            del self._openai_messages[1:next_user]

    def _candidate_models(self) -> list[str]:
        models = [self._active_model]
        if self.config.model not in models:
            models.append(self.config.model)
        for candidate in FALLBACK_MODELS.get(self.config.provider, ()):
            if candidate not in models:
                models.append(candidate)
        return models

    def _post_openai_with_fallback(
        self, headers: dict[str, str], messages: list[dict[str, Any]], tools_payload: list[dict[str, Any]]
    ) -> httpx.Response:
        models = self._candidate_models()
        last_exc: httpx.HTTPError | None = None
        last_resp: httpx.Response | None = None
        for idx, model in enumerate(models):
            body = {
                "model": model,
                "messages": messages,
                "tools": tools_payload,
                "tool_choice": "auto",
                "temperature": 0.2,
            }
            try:
                response = self._client.post(str(self.config.base_url), headers=headers, json=body)
            except httpx.HTTPError as exc:
                last_exc = exc
                if idx + 1 < len(models):
                    print(
                        f"[LLM fallback] {model} hit {type(exc).__name__}; trying {models[idx + 1]}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                raise
            last_resp = response
            if response.status_code in RETRIABLE_STATUS_CODES and idx + 1 < len(models):
                print(
                    f"[LLM fallback] {model} returned {response.status_code}; trying {models[idx + 1]}",
                    file=sys.stderr,
                    flush=True,
                )
                if response.status_code == 429 and self.config.provider == "groq" and "PYTEST_CURRENT_TEST" not in os.environ:
                    try:
                        delay = min(max(float(response.headers.get("retry-after") or 1.2), 0.3), 2.5)
                    except ValueError:
                        delay = 1.2
                    time.sleep(delay)
                continue
            if response.status_code < 400:
                self._active_model = model
            return response
        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc

    def _post_gemini_with_fallback(
        self, headers: dict[str, str], body: dict[str, Any]
    ) -> httpx.Response:
        models = [self.config.model] if self.config.base_url else self._candidate_models()
        last_exc: httpx.HTTPError | None = None
        last_resp: httpx.Response | None = None
        for idx, model in enumerate(models):
            url = (
                self.config.base_url
                or f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            )
            try:
                response = self._client.post(url, headers=headers, json=body)
            except httpx.HTTPError as exc:
                last_exc = exc
                if idx + 1 < len(models):
                    print(
                        f"[Gemini fallback] {model} hit {type(exc).__name__}; trying {models[idx + 1]}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                raise
            last_resp = response
            if response.status_code in RETRIABLE_STATUS_CODES and idx + 1 < len(models):
                print(
                    f"[Gemini fallback] {model} returned {response.status_code}; trying {models[idx + 1]}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            if response.status_code < 400:
                self._active_model = model
            return response
        if last_resp is not None:
            return last_resp
        assert last_exc is not None
        raise last_exc

    def _turn_openai(self, text: str) -> str:
        self._openai_messages.append({"role": "user", "content": text})
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        if self.config.provider == "openrouter":
            headers["HTTP-Referer"] = "http://127.0.0.1:8000"
            headers["X-Title"] = "Voice Trip Planner"

        for _ in range(self.max_tool_rounds):
            tools_payload = self._openai_tools_payload()
            if self.config.provider in ("groq", "ollama"):
                self._trim_openai_history()
            try:
                response = self._post_openai_with_fallback(
                    headers, self._openai_messages, tools_payload
                )
            except httpx.HTTPError:
                self._rollback_openai()
                return "I had a brief connection hiccup with the language model. Please say that again."
            if response.status_code >= 400:
                detail = _extract_api_error(response)
                print(f"[LLM {response.status_code}] {detail}", file=sys.stderr, flush=True)
                self._rollback_openai()
                if response.status_code in (401, 402, 403):
                    return (
                        f"My language model API key was rejected or reached its limit "
                        f"({response.status_code}). Check your API key or run without LLM mode."
                    )
                return f"I hit a language model error ({response.status_code}). Please try again."
            try:
                data = response.json()
            except (ValueError, json.JSONDecodeError):
                self._rollback_openai()
                return "I received an unreadable response from the language model. Please try again."
            if "error" in data and not data.get("choices"):
                self._rollback_openai()
                return "The language model returned an error. Please try again."
            choices = data.get("choices") or []
            if not choices:
                self._rollback_openai()
                return "I did not get a response back. Please repeat that."
            message = choices[0].get("message") or {}
            raw_tool_calls = message.get("tool_calls") or []
            normalized_calls: list[dict[str, Any]] = []
            for idx, call in enumerate(raw_tool_calls):
                fn = call.get("function") or {}
                cname = str(fn.get("name") or "")
                cid = str(call.get("id") or f"call_{idx}_{cname or 'tool'}")
                if call.get("id") != cid:
                    normalized_calls.append({**call, "id": cid})
                else:
                    normalized_calls.append(call)
            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content") or "",
            }
            if normalized_calls:
                assistant_entry["tool_calls"] = normalized_calls
            if message.get("reasoning_details") is not None:
                assistant_entry["reasoning_details"] = message["reasoning_details"]
            self._openai_messages.append(assistant_entry)

            if not normalized_calls:
                return self._finalize_spoken_reply(message.get("content") or "")

            for call in normalized_calls:
                call_id = str(call["id"])
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        parsed = json.loads(raw_args)
                        args = parsed if isinstance(parsed, dict) else {}
                    except json.JSONDecodeError as exc:
                        result = {
                            "isError": True,
                            "code": "InvalidInput",
                            "message": f"Malformed JSON tool arguments: {exc}",
                        }
                        self._openai_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": json.dumps(result, default=str),
                            }
                        )
                        continue
                result, _ = self._invoke_tool(name, args)
                stored_result = (
                    _compact_tool_result(name, result)
                    if self.config.provider in ("groq", "ollama")
                    else result
                )
                self._openai_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(stored_result, default=str),
                    }
                )

        self._rollback_openai()
        return "I needed too many steps to complete that request. Could you rephrase it?"

    # ------------------------------------------------------------------ #
    # Direct Google Gemini REST generateContent tool loop
    # ------------------------------------------------------------------ #

    def _gemini_tools_payload(self) -> list[dict[str, Any]]:
        declarations = [
            {
                "name": spec["name"],
                "description": spec["description"],
                "parameters": sanitize_schema_for_gemini(spec["inputSchema"]),
            }
            for spec in self._discover_tools()
        ]
        return [{"functionDeclarations": declarations}]

    def _turn_gemini(self, text: str) -> str:
        # The traveler's words stay in the history even if this turn fails, so a
        # network hiccup no longer makes the agent forget what was just said. A
        # leftover user turn absorbs the new utterance to keep roles alternating.
        if self._gemini_contents and self._gemini_contents[-1].get("role") == "user":
            self._gemini_contents[-1].setdefault("parts", []).append({"text": text})
        else:
            self._gemini_contents.append({"role": "user", "parts": [{"text": text}]})
        headers = {
            "x-goog-api-key": self.config.api_key,
            "Content-Type": "application/json",
        }
        tools_payload = self._gemini_tools_payload()

        for _ in range(self.max_tool_rounds):
            body = {
                "systemInstruction": {"parts": [{"text": self.system_prompt}]},
                "contents": self._gemini_contents,
                "tools": tools_payload,
                "generationConfig": {"temperature": 0.2},
            }
            try:
                response = self._post_gemini_with_fallback(headers, body)
            except httpx.HTTPError:
                self._rollback_gemini()
                return "I had a brief connection hiccup with Gemini. Please say that again."
            if response.status_code >= 400:
                detail = _extract_api_error(response)
                print(f"[Gemini {response.status_code}] {detail}", file=sys.stderr, flush=True)
                self._rollback_gemini()
                if response.status_code in (401, 402, 403):
                    return (
                        f"My Gemini API key was rejected or reached its limit "
                        f"({response.status_code}). Check GEMINI_API_KEY or run without LLM mode."
                    )
                return f"I hit a Gemini API error ({response.status_code}). Please try again."
            try:
                data = response.json()
            except (ValueError, json.JSONDecodeError):
                self._rollback_gemini()
                return "I received an unreadable response from Gemini. Please try again."
            candidates = data.get("candidates") or []
            if not candidates:
                self._rollback_gemini()
                return "I did not get a response back. Please repeat that."
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []
            # Keep original parts intact (preserves thoughtSignature if emitted by Gemini 2.5+).
            self._gemini_contents.append({"role": "model", "parts": parts})

            function_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not function_calls:
                raw_reply = " ".join(str(p.get("text", "")).strip() for p in parts if p.get("text"))
                return self._finalize_spoken_reply(raw_reply)

            response_parts: list[dict[str, Any]] = []
            for fc in function_calls:
                name = str(fc.get("name") or "")
                args = fc.get("args") or {}
                if not isinstance(args, dict):
                    args = {}
                result, _ = self._invoke_tool(name, args)
                response_parts.append(
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"result": result},
                        }
                    }
                )
            self._gemini_contents.append({"role": "user", "parts": response_parts})

        self._rollback_gemini()
        return "I needed too many steps to complete that request. Could you rephrase it?"
