"""Hides credentials in a report before it is embedded or stored.

The shared redactor (`workplace-protocols redact --jsonl`) does the work. It stays running and is
used under a lock. If it is missing or does not answer, nothing is stored: unchecked text never
reaches the database or the embeddings provider."""

import json
import os
import re
import subprocess
import threading

from .errors import WallError

TIMEOUT = 2.0
FAILED = "The report was not stored: the secret check did not answer. Try again."

_MAILBOX_KEY = re.compile(r"\bmbx_[A-Za-z0-9_-]{8,}")
_lock = threading.Lock()
_proc: subprocess.Popen[str] | None = None


def _stop() -> None:
    global _proc
    if _proc is not None:
        _proc.kill()
        _proc.wait()
        _proc = None


def _redact(line: str) -> str:
    global _proc
    if _proc is None or _proc.poll() is not None:
        command = os.environ.get("WALLS_REDACTOR") or "workplace-protocols"
        _proc = subprocess.Popen(
            [command, "redact", "--jsonl"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    # A timer kills a process that does not answer, which ends the blocking readline.
    timer = threading.Timer(TIMEOUT, _proc.kill)
    timer.start()
    try:
        _proc.stdin.write(line + "\n")
        _proc.stdin.flush()
        answer = _proc.stdout.readline()
    finally:
        timer.cancel()
    if not answer:
        raise OSError("redactor gave no answer")
    return json.loads(answer)


def scrub(text: str) -> str:
    with _lock:
        try:
            text = _redact(json.dumps(text))
        except (OSError, ValueError):
            _stop()
            raise WallError(FAILED) from None
    return _MAILBOX_KEY.sub("[hidden: mailbox key]", text)
