"""One-command hackathon stage launcher.

Starts a clean throwaway MCP server, opens the live Judge Audit X-Ray
dashboard (`/xray`) in the browser, and launches either the adversarial
chaos demo (`--chaos`) or the conversational voice agent (`--llm` / `--tts` / `--mic`).

Examples:
    .venv/Scripts/python.exe demo/stage.py --trace
    .venv/Scripts/python.exe demo/stage.py --tts --mic --trace
    .venv/Scripts/python.exe demo/stage.py --chaos --keep-open
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.api import HttpApi  # noqa: E402
from agent.host import run  # noqa: E402
from agent.llm_brain import load_dotenv  # noqa: E402
from agent.voice import configure_console  # noqa: E402
from demo.chaos_demo import run_chaos  # noqa: E402


def _pick_port(preferred: int) -> int:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return int(sock.getsockname()[1])
        except OSError:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])


def _wait(base: str, server: subprocess.Popen[Any] | None = None, log_path: Path | None = None, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if server is not None and server.poll() is not None:
            detail = ""
            if log_path and log_path.exists():
                detail = "\n" + log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
            raise RuntimeError(f"server exited early with code {server.returncode}{detail}")
        try:
            if httpx.get(f"{base}/health", timeout=1.0).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{base} never became healthy")


def _should_auto_llm() -> bool:
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or os.environ.get("OPENAI_API_KEY"):
        return True
    or_key = os.environ.get("OPENROUTER_API_KEY")
    if not or_key:
        return False
    try:
        resp = httpx.get(
            "https://openrouter.ai/api/v1/auth/key",
            headers={"Authorization": f"Bearer {or_key}"},
            timeout=2.5,
        )
        if resp.status_code == 200:
            data = resp.json().get("data") or {}
            remaining = data.get("limit_remaining")
            if remaining is not None and float(remaining) <= 0:
                print(
                    "[Warning] OPENROUTER_API_KEY has $0 remaining; falling back to Deterministic Rule Brain. "
                    "Set GEMINI_API_KEY or top up OpenRouter for LLM mode.",
                    file=sys.stderr,
                    flush=True,
                )
                return False
        return True
    except Exception:
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hackathon stage launcher (MCP + X-Ray + Voice/LLM)")
    parser.add_argument("--port", type=int, default=8000, help="Preferred port (falls back if busy)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open /xray automatically")
    parser.add_argument("--llm", action="store_true", help="Force LLM mode")
    parser.add_argument("--no-llm", action="store_true", help="Force deterministic rule-based brain")
    parser.add_argument("--llm-provider", choices=["auto", "gemini", "openrouter", "openai"], default="auto")
    parser.add_argument("--model", default=None, help="Override LLM model id")
    parser.add_argument("--tts", action="store_true", help="Speak replies aloud")
    parser.add_argument("--mic", action="store_true", help="Listen on microphone")
    parser.add_argument("--trace", action="store_true", help="Print MCP tool calls to stderr")
    parser.add_argument("--script", type=Path, help="Optional script file to replay")
    parser.add_argument("--chaos", action="store_true", help="Run the Break-My-System chaos audit demo")
    parser.add_argument("--keep-open", action="store_true", help="Keep server open after script/chaos")
    args = parser.parse_args(argv)

    configure_console()
    load_dotenv()
    port = _pick_port(args.port)
    base = f"http://127.0.0.1:{port}"
    workdir = Path(tempfile.mkdtemp(prefix="trip-stage-"))
    env = {
        **os.environ,
        "TRIP_DB": str(workdir / "trip.db"),
        "TRIP_DATA_DIR": str(workdir / "data"),
        "TRIP_KEYS_DIR": str(workdir / "keys"),
        "TRIP_API_TOKENS": "dev-token:traveler",
        "PYTHONPATH": str(ROOT),
    }

    log_path = workdir / "server.log"
    log_handle = open(log_path, "w", encoding="utf-8")
    server = subprocess.Popen(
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
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait(base, server=server, log_path=log_path)
        xray_url = f"{base}/xray?token=dev-token"
        use_llm = True if args.llm else (False if args.no_llm else _should_auto_llm())
        print(f"MCP Server        : {base}/mcp", flush=True)
        print(f"Judge Audit X-Ray : {xray_url}", flush=True)
        print(f"Agent Brain       : {'LLM (' + args.llm_provider + ')' if use_llm else 'Deterministic Rule Brain'}", flush=True)
        if not args.no_browser:
            webbrowser.open(xray_url)

        api = HttpApi(base_url=base, token="dev-token", user="traveler")
        api.initialize()

        exit_code = 0
        if args.chaos:
            ok = run_chaos(api)
            exit_code = 0 if ok else 1
        else:
            run(
                api,
                script=args.script,
                tts=args.tts,
                mic=args.mic,
                llm=use_llm,
                llm_provider=args.llm_provider,
                llm_model=args.model,
                trace=args.trace,
            )

        if args.keep_open:
            input(f"\nX-Ray stays live at {xray_url} — press Enter to shut down...")
        return exit_code
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        finally:
            log_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
