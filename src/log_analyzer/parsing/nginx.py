"""Record parser for Nginx error-log lines (single line per record).

    2024/01/15 10:23:45 [error] 1234#0: *567 connect() failed (111: Connection
    refused) while connecting to upstream, client: 1.2.3.4, ...
    request: "GET /api/x HTTP/1.1", upstream: "...", host: "x"

Only error/crit/alert/emerg levels are kept; a stable class is derived from the
message text. The request path IS available here (same line), unlike Rails.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .base import ExceptionEvent, ParseOptions

_LINE_RE = re.compile(
    r"^(?P<date>\d{4}/\d{2}/\d{2})\s+(?P<time>\d{2}:\d{2}:\d{2})\s+"
    r"\[(?P<lvl>\w+)\]\s+(?P<rest>.*)$"
)
_REQUEST_RE = re.compile(r'request:\s+"[A-Z]+\s+(?P<path>[^ "?]+)')
_FIELDS_RE = re.compile(r",\s+[a-z_]+:\s")

_INGEST_LEVELS = {"error", "crit", "alert", "emerg"}
_CRITICAL_LEVELS = {"crit", "alert", "emerg"}

_CLASS_RULES: list[tuple[str, str]] = [
    ("upstream timed out", "Nginx::UpstreamTimeout"),
    ("connection refused", "Nginx::ConnectionRefused"),
    ("no live upstreams", "Nginx::NoLiveUpstreams"),
    ("connection reset by peer", "Nginx::ConnectionReset"),
    ("upstream prematurely closed", "Nginx::UpstreamClosed"),
    ("client intended to send too large body", "Nginx::BodyTooLarge"),
    ("ssl_", "Nginx::TLSError"),
    ("ssl handshake", "Nginx::TLSError"),
    ("worker_connections are not enough", "Nginx::WorkerConnExhausted"),
    ("permission denied", "Nginx::PermissionDenied"),
    ("no such file or directory", "Nginx::FileNotFound"),
]


def _classify(message: str) -> str:
    low = message.lower()
    for fragment, cls in _CLASS_RULES:
        if fragment in low:
            return cls
    return "Nginx::Error"


def parse(raw_text: str, occurred_at: datetime, source_name: str,
          opts: ParseOptions, request_path: str | None = None) -> ExceptionEvent | None:
    line = raw_text.strip("\n")
    m = _LINE_RE.match(line)
    if not m or m.group("lvl") not in _INGEST_LEVELS:
        return None

    rest = m.group("rest")
    field_match = _FIELDS_RE.search(rest)
    message = (rest[: field_match.start()] if field_match else rest).strip()

    req = _REQUEST_RE.search(rest)
    path = request_path or (req.group("path") if req else None)
    cls = _classify(message)
    severity = "critical" if m.group("lvl") in _CRITICAL_LEVELS else "warning"

    # Prefer the in-line nginx timestamp when present; Fluent Bit's record ts is a
    # fine fallback.
    try:
        occurred_at = datetime.strptime(
            f"{m.group('date')} {m.group('time')}", "%Y/%m/%d %H:%M:%S"
        ).replace(tzinfo=timezone.utc)
    except ValueError:
        pass

    return ExceptionEvent(
        source_name=source_name,
        exception_class=cls,
        message=message,
        occurred_at=occurred_at,
        top_frames=[],
        request_path=path,
        severity=severity,
        raw_excerpt=line,
    ).finalize(max_message_chars=opts.max_message_chars, max_raw_chars=opts.max_raw_chars)
