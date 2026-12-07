"""The No Screens finale, full stack: agent -> MCP over HTTP -> ledger.

Starts the server, runs the agent with the judge's script, then reads the money
from the server's own `/money` endpoint and checks the signature.

    python demo/voice_finale.py            # text
    python demo/voice_finale.py --tts      # speak, if a voice is installed
    python demo/voice_finale.py --mic      # take the judge's lines from a mic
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

SCRIPT = ROOT / "demo" / "voice_finale.txt"


def _free_port() -> int:
    with socket.socket() as sock:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Full-stack voice finale")
    parser.add_argument("--tts", action="store_true")
    parser.add_argument("--mic", action="store_true")
    parser.add_argument("--llm", action="store_true", help="Use Gemini/OpenRouter LLM brain")
    parser.add_argument("--llm-provider", choices=["auto", "gemini", "openrouter", "openai"], default="auto")
    parser.add_argument("--model", default=None)
    parser.add_argument("--trace", action="store_true", help="Print MCP tool calls to stderr")
    parser.add_argument("--open-xray", action="store_true", help="Open Judge Audit X-Ray in browser")
    parser.add_argument("--keep-open", action="store_true", help="Keep server alive after script for X-Ray inspection")
    args = parser.parse_args(argv)

    configure_console()
    load_dotenv()
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    workdir = Path(tempfile.mkdtemp(prefix="trip-demo-"))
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
        print(f"Judge Audit X-Ray: {xray_url}", flush=True)
        if args.open_xray:
            webbrowser.open(xray_url)
        api = HttpApi(base_url=base, token="dev-token", user="traveler")
        brain = run(
            api,
            script=None if args.mic else SCRIPT,
            tts=args.tts,
            mic=args.mic,
            llm=args.llm,
            llm_provider=args.llm_provider,
            llm_model=args.model,
            trace=args.trace,
        )
        if brain.trip_id is None:
            print("No trip was created.", file=sys.stderr)
            return 1

        money = httpx.get(f"{base}/money/{brain.trip_id}",
                          headers={"Authorization": "Bearer dev-token"}).json()
        ledger_view = api.call("get_ledger", trip_id=brain.trip_id)
        certificate = api.call("issue_certificate", trip_id=brain.trip_id)
        verified = api.call(
            "verify_certificate",
            payload=certificate["payload"],
            signature_b64=certificate["signature_b64"],
        )

        print("\n" + "=" * 62)
        print(f"committed   {money['committed_paise'] / 100:>12,.2f}")
        print(f"fees        {money['penalties_paise'] / 100:>12,.2f}")
        print(f"spent       {money['spent_paise'] / 100:>12,.2f}")
        print(f"unallocated {money['unallocated_paise'] / 100:>12,.2f}")
        print(f"budget      {money['initial_budget_paise'] / 100:>12,.2f}")
        print("=" * 62)

        checks = {
            "ledger verifies": ledger_view["verification"]["ok"],
            "spent + unallocated = budget": money["reconciles"],
            "figures pinned for the demo": money["spent_paise"] == 2_700_000
            and money["unallocated_paise"] == 1_300_000,
            "certificate signature valid": verified["valid"],
        }
        for label, passed in checks.items():
            print(f"  [{'PASS' if passed else 'FAIL'}] {label}")
        if args.keep_open:
            input(f"\nX-Ray stays live at {xray_url} — press Enter to stop server...")
        return 0 if all(checks.values()) else 1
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
