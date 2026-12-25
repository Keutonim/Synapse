"""Deterministic crash injection for the crash-recovery work (plan D5).

Inert unless the environment variable KB_FAILPOINT equals the failpoint name,
so a real run can never trip it by accident.
"""
import os

ENV = "KB_FAILPOINT"


class CrashInjected(BaseException):
    """Raised by a test-provided on_hit callable instead of killing the process."""


def enabled(name: str) -> bool:
    return os.environ.get(ENV) == name


def failpoint(name: str, on_hit=None) -> None:
    """Crash injection. Default abort = os._exit(137) (no flush, no atexit, no
    cleanup - the portable stand-in for SIGKILL). Tests pass on_hit=raise_."""
    if not enabled(name):
        return
    print(f"FAILPOINT {name}", flush=True)
    (on_hit or (lambda: os._exit(137)))()
