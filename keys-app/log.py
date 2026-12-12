"""Structured log of every interaction: one JSON object per line, to stdout and to a daily file.

Databricks tokens and secret URL parts never reach the log. Everything written is scrubbed here as a last resort,
but callers should log shapes (see `shape`) instead of raw values that may contain a secret.
"""

import json
import logging
import re
import secrets
import sys
import time
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

KEEP_DAYS = 90
_logger = logging.getLogger("de2")
_context: ContextVar[dict | None] = ContextVar("log_context", default=None)
_known_secrets: list[str] = []

_TOKEN = re.compile(r"\bd[a-z]{3}[0-9a-fA-F]{8,}(-\d+)?")
_SECRET_PATH = re.compile(r"/(hand-in|submissions|me|de2-admin)/(?!static\b|client-log\b)[^/\s?\"'\\]+")


def setup(data_dir: Path, known_secrets: list[str]) -> None:
    _known_secrets[:] = known_secrets
    folder = data_dir / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    for handler in _logger.handlers[:]:
        _logger.removeHandler(handler)
        handler.close()
    _logger.setLevel(logging.INFO)
    _logger.propagate = False
    file = TimedRotatingFileHandler(
        folder / "app.log", when="midnight", backupCount=KEEP_DAYS, encoding="utf-8", utc=True
    )
    for handler in (logging.StreamHandler(sys.stdout), file):
        handler.setFormatter(logging.Formatter("%(message)s"))
        _logger.addHandler(handler)


def scrub(text: str) -> str:
    for value in _known_secrets:
        text = text.replace(value, "***")
    return _TOKEN.sub("[token]", _SECRET_PATH.sub(r"/\1/***", text))


def shape(value: str) -> dict:
    """Describe a value that may be a secret without revealing it."""
    return {
        "length": len(value),
        "starts_with_dapi": value.startswith("dapi"),
        "has_whitespace": any(c.isspace() for c in value),
        "ascii": value.isascii(),
    }


def bind(**fields) -> None:
    """Add fields to every later event of the current request."""
    context = _context.get()
    if context is not None:
        context.update(fields)


def event(name: str, **fields) -> None:
    line = {"time": datetime.now(UTC).isoformat(timespec="milliseconds"), "event": name}
    line |= (_context.get() or {}) | fields
    _logger.info(scrub(json.dumps(line, ensure_ascii=False, default=str)))


def _safe_path(path: str) -> str:
    path = _SECRET_PATH.sub(r"/\1/***", path[:300])
    # A mistyped address can still contain a secret, so hide every long part.
    return "/".join("***" if len(part) >= 16 else part for part in path.split("/"))


class RequestLog:
    """Logs one line per request and gives all events of a request the same id."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        path, started, status = scope["path"], time.perf_counter(), None
        reset = _context.set({"request": secrets.token_hex(4)})

        async def send_and_note_status(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message["headers"],
                    (b"x-request-id", _context.get()["request"].encode()),
                ]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note_status)
        except Exception as e:
            event("crash", path=_safe_path(path), error=repr(e), traceback=traceback.format_exc())
            status = status or 500
            raise
        finally:
            quiet = path == "/health" or "/static/" in path
            if not quiet or (status or 500) >= 400:
                parts = path.strip("/").split("/")
                event(
                    "request",
                    method=scope["method"],
                    path=_safe_path(path),
                    link_length=len(parts[1]) if len(parts) > 1 else None,
                    status=status,
                    ms=round((time.perf_counter() - started) * 1000),
                    host=headers.get("host"),
                    ip=headers.get("x-forwarded-for", (scope.get("client") or ["?"])[0]),
                    browser=headers.get("user-agent", "")[:200],
                )
            _context.reset(reset)
