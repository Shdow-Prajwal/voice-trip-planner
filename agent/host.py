"""Run the voice agent against a live MCP server.

    python -m agent.host                          # interactive, deterministic brain
    python -m agent.host --llm                    # interactive, Gemini / OpenRouter LLM
    python -m agent.host --llm --tts --mic        # full voice + LLM
    python -m agent.host --script demo/voice_finale.txt

The traveler only ever speaks; every state change goes through an MCP tool call
and every price comes from a tool result.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from .api import HttpApi
from .brain import Brain
from .llm_brain import LLMBrain, LLMConfigError, load_dotenv
from .voice import _play_confirmation_chime, configure_console, listen, speak


def _trace_tool(name: str, args: dict[str, Any], result: dict[str, Any], is_error: bool) -> None:
    status = f"BLOCKED {result.get('code', 'Error')}" if is_error else "OK"
    print(f"  [MCP] {name}({args}) -> {status}", file=sys.stderr, flush=True)


def run(
    api: Any,
    *,
    script: Path | None = None,
    tts: bool = False,
    mic: bool = False,
    echo: bool = True,
    llm: bool | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    trace: bool = False,
    voice_only: bool = False,
) -> Brain | LLMBrain:
    if voice_only:
        tts = True
        mic = True
    use_llm = (
        os.environ.get("TRIP_LLM", "0") in ("1", "true", "True", "yes")
        if llm is None
        else llm
    )
    if use_llm:
        brain: Brain | LLMBrain = LLMBrain(
            api,
            provider=llm_provider,
            model=llm_model,
            on_tool_call=_trace_tool if trace else None,
        )
    else:
        brain = Brain(api)

    def _say_and_log(speaker_text: str) -> None:
        if tts and getattr(brain, "pending", None):
            _play_confirmation_chime()
        if voice_only:
            speak(speaker_text, tts=tts, quiet_print=True)
        else:
            speak(speaker_text, tts=tts)
        if hasattr(api, "record_transcript"):
            api.record_transcript("Agent", speaker_text, getattr(brain, "trip_id", None))

    try:
        if script is not None:
            for line in script.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if echo and not voice_only:
                    print(f"Traveler: {line}", flush=True)
                if hasattr(api, "record_transcript"):
                    api.record_transcript("Traveler", line, getattr(brain, "trip_id", None))
                reply = brain.turn(line)
                _say_and_log(reply)
            return brain

        if voice_only:
            print("[Voice Trip Planner active — speak naturally; say 'quit' or press Ctrl+C to exit]", flush=True)
        _say_and_log("Tell me where you want to go, the dates, and your budget.")
        while True:
            utterance = listen(mic=mic, quiet_print=True) if voice_only else listen(mic=mic)
            if utterance is None:
                break
            if not utterance:
                _say_and_log("I'm listening.")
                continue
            if hasattr(api, "record_transcript"):
                api.record_transcript("Traveler", utterance, getattr(brain, "trip_id", None))
            if utterance.lower().strip(" .,!?") in ("quit", "quite", "exit", "bye", "stop", "goodbye"):
                _say_and_log("Goodbye.")
                break
            _say_and_log(brain.turn(utterance))
        return brain
    finally:
        if hasattr(brain, "close"):
            brain.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Voice-first trip planner agent")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="MCP server base URL")
    parser.add_argument("--token", default="dev-token", help="Bearer token")
    parser.add_argument("--user", default="traveler", help="Principal the token belongs to")
    parser.add_argument("--script", type=Path, help="File of traveler utterances, one per line")
    parser.add_argument("--tts", action="store_true", help="Speak replies if TTS is available")
    parser.add_argument("--mic", action="store_true", help="Listen on a microphone if available")
    parser.add_argument("--voice", action="store_true", help="Hands-free voice mode (enables --tts --mic and hides terminal chat transcript)")
    parser.add_argument("--fast-tts", action="store_true", help="Use instant offline Windows SAPI speech instead of cloud neural TTS")
    parser.add_argument("--quiet", action="store_true", help="Do not echo scripted lines")
    parser.add_argument("--llm", action="store_true", help="Use Gemini/OpenRouter LLM instead of rule brain")
    parser.add_argument("--llm-provider", choices=["auto", "gemini", "openrouter", "openai"], default="auto")
    parser.add_argument("--model", default=None, help="Override LLM model id")
    parser.add_argument("--trace", action="store_true", help="Print MCP tool calls to stderr")
    args = parser.parse_args(argv)

    if args.fast_tts:
        os.environ["TRIP_NEURAL_TTS"] = "0"

    configure_console()
    load_dotenv()
    api = HttpApi(base_url=args.url, token=args.token, user=args.user)
    try:
        api.initialize()
    except Exception as exc:  # noqa: BLE001 - the message is the point
        print(f"Could not reach {args.url}: {exc}", file=sys.stderr)
        return 2
    try:
        run(
            api,
            script=args.script,
            tts=args.tts,
            mic=args.mic,
            echo=not args.quiet,
            llm=args.llm,
            llm_provider=args.llm_provider,
            llm_model=args.model,
            trace=args.trace,
            voice_only=args.voice,
        )
    except LLMConfigError as exc:
        print(f"LLM configuration error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
