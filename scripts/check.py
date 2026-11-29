"""Run every check a change has to pass: the suite and both demos.

This is the local stand-in for CI: one command, one exit status, no network and
no assumption about the working directory. Anything that fails is named at the
end, so a red run says which part went red.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CHECKS = [
    ("tests", [sys.executable, "-m", "pytest", "-q"]),
    ("finale (in-process)", [sys.executable, "demo/finale_demo.py"]),
    ("finale (full stack)", [sys.executable, "demo/voice_finale.py"]),
    ("chaos (break-my-system)", [sys.executable, "demo/chaos_demo.py"]),
]


def main() -> int:
    failed: list[str] = []
    for name, command in CHECKS:
        print(f"\n=== {name} ===", flush=True)
        started = time.monotonic()
        code = subprocess.run(command, cwd=ROOT).returncode
        elapsed = time.monotonic() - started
        print(f"--- {name}: exit {code} in {elapsed:.1f}s", flush=True)
        if code != 0:
            failed.append(name)

    print()
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print(f"OK: {len(CHECKS)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
