"""Opt-in provider fault injection.

Real providers time out, sell out and change price mid-flow. The simulator is
deterministic, so those paths would otherwise be unreachable and untested. Tests
(and only tests) arm a fault for the next N calls of an operation:

    faults.inject("hold", "NotAvailable", times=1)

Nothing is armed by default, so production behaviour is unchanged and a fault
can never leak into a demo by accident.
"""

from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from . import errors

_QUEUES: dict[str, deque[type[errors.ToolError]]] = defaultdict(deque)

_CODES: dict[str, type[errors.ToolError]] = {
    "NotAvailable": errors.NotAvailable,
    "ProviderTimeout": errors.ProviderTimeout,
    "Conflict": errors.Conflict,
    "QuoteExpired": errors.QuoteExpired,
}


def inject(operation: str, code: str = "ProviderTimeout", *, times: int = 1, message: str | None = None) -> None:
    error_cls = _CODES.get(code)
    if error_cls is None:
        raise ValueError(f"unknown injected fault {code!r}; known: {sorted(_CODES)}")
    for _ in range(max(times, 1)):
        _QUEUES[operation].append((error_cls, message))  # type: ignore[arg-type]


def check(operation: str, **details: Any) -> None:
    """Raise the next armed fault for this operation, if any."""
    queue = _QUEUES.get(operation)
    if not queue:
        return
    error_cls, message = queue.popleft()
    raise error_cls(  # type: ignore[misc]
        message or f"{error_cls.code}: simulated provider failure during {operation}",
        operation=operation,
        injected=True,
        **details,
    )


def clear() -> None:
    _QUEUES.clear()


def armed() -> dict[str, int]:
    return {op: len(queue) for op, queue in _QUEUES.items() if queue}
