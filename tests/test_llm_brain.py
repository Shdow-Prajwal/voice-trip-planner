"""Tests for the LLM-backed conversational brain (`agent/llm_brain.py`).

Uses mocked `httpx` responses wired directly to the real `InProcessApi` MCP
handlers, so both OpenRouter/OpenAI and Google Gemini tool-calling loops,
approval gates, error propagation, and schema sanitization are verified
deterministically offline.
"""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from agent.api import InProcessApi
from agent.llm_brain import (
    LLMBrain,
    LLMConfigError,
    clean_for_speech,
    load_dotenv,
    resolve_llm_config,
    sanitize_schema_for_gemini,
)
from app import tools


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_resolve_llm_config_prefers_gemini_then_openrouter(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("TRIP_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("TRIP_LLM_MODEL", raising=False)

    with pytest.raises(LLMConfigError):
        resolve_llm_config()

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    cfg = resolve_llm_config()
    assert cfg.provider == "openrouter"
    assert cfg.model == "google/gemini-3.8-flash"

    monkeypatch.setenv("GEMINI_API_KEY", "gem-test")
    cfg2 = resolve_llm_config()
    assert cfg2.provider == "gemini"
    assert cfg2.model == "gemini-flash-lite-latest"

    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    cfg3 = resolve_llm_config()
    assert cfg3.provider == "groq"
    assert cfg3.model == "openai/gpt-oss-120b"

    cfg_ollama = resolve_llm_config(provider="ollama")
    assert cfg_ollama.provider == "ollama"
    assert cfg_ollama.model == "qwen2.5:7b"
    assert cfg_ollama.base_url == "http://127.0.0.1:11434/v1/chat/completions"


def test_sanitize_schema_for_gemini_strips_unsupported_fields():
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "budget_rupees": {"type": ["string", "number"], "description": "Budget"},
            "preferences": {"type": "object", "description": "Soft preferences like flight_preference"},
            "items": {"type": "array", "items": {"type": ["integer", "null"], "additionalProperties": False}},
        },
        "required": ["budget_rupees"],
    }
    cleaned = sanitize_schema_for_gemini(schema)
    assert "additionalProperties" not in cleaned
    assert cleaned["properties"]["budget_rupees"]["type"] == "string"
    assert cleaned["properties"]["preferences"]["properties"]["flight_preference"]["type"] == "string"
    assert cleaned["properties"]["items"]["items"]["type"] == "integer"
    assert "additionalProperties" not in cleaned["properties"]["items"]["items"]


def test_load_dotenv_sets_missing_keys_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("TRIP_LLM_MODEL", "custom-model")
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\nGEMINI_API_KEY='gem-from-file'\nTRIP_LLM_MODEL=ignored\nEMPTY=\n",
        encoding="utf-8",
    )
    loaded = load_dotenv(dotenv)
    assert loaded == 1
    assert resolve_llm_config(provider="gemini").api_key == "gem-from-file"
    assert resolve_llm_config(provider="gemini").model == "custom-model"


def test_clean_for_speech_removes_markdown():
    raw = "<think>internal chain of thought</think>\n## Options\n- **DG101** at `₹12,000`\n- *SG202* at ₹11,500"
    assert clean_for_speech(raw) == "Options DG101 at ₹12,000 *SG202* at ₹11,500"
    assert clean_for_speech("**Book** `Hotel Sunshine`?") == "Book Hotel Sunshine?"


def test_llm_brain_openrouter_loop_executes_approval_and_commits(env):
    state = {"step": 0, "trip_id": None, "booking_id": None, "token": None}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        messages = payload["messages"]
        assert payload["tools"], "MCP tools must be sent to the model"

        last = messages[-1]
        if last["role"] == "user":
            state["step"] += 1
            if state["step"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "create_trip",
                                                "arguments": json.dumps(
                                                    {
                                                        "origin": "Delhi",
                                                        "destination": "Mumbai",
                                                        "start_date": "2026-05-01",
                                                        "end_date": "2026-05-04",
                                                        "budget_rupees": "40000",
                                                        "preferences": {"flight_preference": "morning"},
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                )
            # Second user turn: confirm with saved token!
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_4",
                                        "type": "function",
                                        "function": {
                                            "name": "confirm_flight",
                                            "arguments": json.dumps(
                                                {
                                                    "trip_id": state["trip_id"],
                                                    "booking_id": state["booking_id"],
                                                    "approval_token": state["token"],
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

        # Tool result handling
        tool_result = json.loads(last["content"])
        if last["tool_call_id"] == "call_1":
            state["trip_id"] = tool_result["trip_id"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "search_flights",
                                            "arguments": json.dumps({"trip_id": state["trip_id"]}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if last["tool_call_id"] == "call_2":
            quote_id = tool_result["recommended"]["quote_id"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_3",
                                        "type": "function",
                                        "function": {
                                            "name": "hold_flight",
                                            "arguments": json.dumps(
                                                {"trip_id": state["trip_id"], "quote_id": quote_id}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if last["tool_call_id"] == "call_3":
            state["booking_id"] = tool_result["booking_id"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_3b",
                                        "type": "function",
                                        "function": {
                                            "name": "request_approval",
                                            "arguments": json.dumps(
                                                {
                                                    "trip_id": state["trip_id"],
                                                    "action": "confirm_flight",
                                                    "target_id": state["booking_id"],
                                                }
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if last["tool_call_id"] == "call_3b":
            state["token"] = tool_result["approval_token"]
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": f"**{tool_result['phrase']}**"}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": tool_result["spoken"]}}]},
        )

    traces: list[str] = []
    brain = LLMBrain(
        InProcessApi(user="anna"),
        today=date(2026, 1, 1),
        provider="openrouter",
        api_key="or-fake",
        http_client=_mock_client(handler),
        on_tool_call=lambda name, _a, _r, err: traces.append(f"{name}:{err}"),
    )

    reply1 = brain.turn("Plan Delhi to Mumbai May 1, 3 nights, budget 40000 and hold the morning flight.")
    assert brain.trip_id == state["trip_id"]
    assert brain.pending is not None
    assert "**" not in reply1
    assert "Shall I go ahead?" in reply1

    reply2 = brain.turn("Yes, confirm it.")
    assert "confirmed" in reply2.lower()
    assert brain.pending is None
    assert traces == [
        "create_trip:False",
        "search_flights:False",
        "hold_flight:False",
        "request_approval:False",
        "confirm_flight:False",
    ]
    money = tools.call_tool("get_budget", {"trip_id": brain.trip_id})["money"]
    assert money["committed_paise"] == 1_200_000
    assert money["reconciles"]


def test_llm_brain_gemini_handles_errors_and_thought_signatures(env):
    trip = tools.call_tool(
        "create_trip",
        {
            "user_id": "anna",
            "origin": "Delhi",
            "destination": "Mumbai",
            "start_date": "2026-05-01",
            "end_date": "2026-05-04",
            "budget_rupees": "5000",
        },
    )
    flights = tools.call_tool("search_flights", {"trip_id": trip["trip_id"]})
    quote_id = flights["ranked"][0]["quote_id"]
    seen_sig = {"preserved": False}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "gem-fake"
        payload = json.loads(request.content.decode("utf-8"))
        contents = payload["contents"]
        last = contents[-1]
        if last["role"] == "user" and "text" in last["parts"][0]:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "hold_flight",
                                            "args": {"trip_id": trip["trip_id"], "quote_id": quote_id},
                                        },
                                        "thoughtSignature": "sig-abc-123",
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        # Verify thoughtSignature from model turn was preserved verbatim in history.
        model_turn = contents[-2]
        seen_sig["preserved"] = model_turn["parts"][0].get("thoughtSignature") == "sig-abc-123"
        err_result = last["parts"][0]["functionResponse"]["response"]["result"]
        assert err_result["isError"] is True
        assert err_result["code"] == "OverBudget"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": err_result["message"]}],
                        }
                    }
                ]
            },
        )

    brain = LLMBrain(
        InProcessApi(user="anna"),
        provider="gemini",
        api_key="gem-fake",
        http_client=_mock_client(handler),
    )
    reply = brain.turn("Hold that flight.")
    assert seen_sig["preserved"] is True
    assert "short by" in reply.lower()


def test_llm_brain_network_failure_preserves_history(env):
    def failing(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    brain = LLMBrain(
        InProcessApi(user="anna"),
        provider="openrouter",
        api_key="or-fake",
        http_client=_mock_client(failing),
    )
    reply = brain.turn("Hello")
    assert "connection" in reply.lower()
    # The failed turn keeps the traveler's own words so the next turn still has context.
    assert brain._openai_messages[-1] == {"role": "user", "content": "Hello"}


def test_gemini_falls_back_from_default_to_next_lite_on_retriable_error(env):
    tried_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tried_urls.append(str(request.url))
        if "gemini-flash-lite-latest" in str(request.url):
            return httpx.Response(503, json={"error": {"message": "temporarily overloaded"}})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"role": "model", "parts": [{"text": "Fallback succeeded."}]}}]},
        )

    brain = LLMBrain(
        InProcessApi(user="anna"),
        provider="gemini",
        api_key="gem-fake",
        http_client=_mock_client(handler),
    )
    reply = brain.turn("Hello")
    assert reply == "Fallback succeeded."
    assert any("gemini-flash-lite-latest" in u for u in tried_urls)
    assert any("gemini-3.5-flash-lite" in u for u in tried_urls)


def test_groq_fallback_ollama_and_no_hardcoded_prompt_dates(env):
    from agent.llm_brain import load_system_prompt

    prompt = load_system_prompt(user_id="traveler", today=date(2026, 12, 1))
    assert "2026-05-01" not in prompt
    assert "2026-05-04" not in prompt
    assert "NEVER invent, guess, or default" in prompt

    seen_models: list[str] = []

    def groq_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        assert "api.groq.com" in str(request.url)
        if body["model"] == "openai/gpt-oss-120b":
            return httpx.Response(503, json={"error": {"message": "busy"}})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "From which city?"}}]},
        )

    groq_brain = LLMBrain(
        InProcessApi(user="anna"),
        provider="groq",
        api_key="gsk-fake",
        http_client=_mock_client(groq_handler),
    )
    assert groq_brain.turn("Delhi") == "From which city?"
    assert seen_models == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    assert len(groq_brain._openai_tools_payload()) == 5
    groq_brain.trip_id = "trip_demo"
    assert len(groq_brain._openai_tools_payload()) > 20

    ollama_urls: list[str] = []

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        ollama_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Ollama ready."}}]},
        )

    ollama_brain = LLMBrain(
        InProcessApi(user="anna"),
        provider="ollama",
        http_client=_mock_client(ollama_handler),
    )
    assert ollama_brain.turn("Hello") == "Ollama ready."
    assert ollama_urls == ["http://127.0.0.1:11434/v1/chat/completions"]
    assert len(ollama_brain._openai_tools_payload()) == 5
    ollama_brain.trip_id = "trip_local"
    assert len(ollama_brain._openai_tools_payload()) > 20
