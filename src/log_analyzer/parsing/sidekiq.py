"""Record parser for Sidekiq logs (text formatter via a custom multiline parser,
or the JSON formatter as a single line).

Assembled text record:

    2024-01-15T10:23:45.1Z 1 TID-abc WARN: RuntimeError: boom
    2024-01-15T10:23:45.1Z 1 TID-abc WARN: /app/jobs/hard_worker.rb:5:in `perform'
    2024-01-15T10:23:45.1Z 1 TID-abc WARN: /app/lib/runner.rb:9:in `run'

JSON record:

    {"ts":"2024-...","lvl":"WARN","msg":"boom","err":"RuntimeError"}
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from .base import ExceptionEvent, ParseOptions, build_frames, severity_for
from .normalize import parse_frame

_LINE_RE = re.compile(
    r"^(?P<ts>\S+)\s+.*?\b(?P<lvl>DEBUG|INFO|WARN|ERROR|FATAL)\b:?\s*(?P<content>.*)$"
)
_ERR_HEADER_RE = re.compile(r"^(?P<cls>[A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)*): (?P<msg>.+)$")
_ERR_LEVELS = {"WARN", "ERROR", "FATAL"}


def _looks_like_exception_class(cls: str) -> bool:
    return cls.endswith(("Error", "Exception")) or "::" in cls


def parse(raw_text: str, occurred_at: datetime, source_name: str,
          opts: ParseOptions, request_path: str | None = None) -> ExceptionEvent | None:
    stripped = raw_text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return _parse_json(stripped, occurred_at, source_name, opts)

    cls = msg = ""
    frame_lines: list[str] = []
    found = False
    for line in raw_text.splitlines():
        m = _LINE_RE.match(line)
        if not m or m.group("lvl") not in _ERR_LEVELS:
            continue
        content = m.group("content").strip()
        if not found:
            h = _ERR_HEADER_RE.match(content)
            if h and _looks_like_exception_class(h.group("cls")):
                cls, msg, found = h.group("cls"), h.group("msg"), True
            continue
        if parse_frame(content) is not None:
            frame_lines.append(content)

    if not found:
        return None

    return ExceptionEvent(
        source_name=source_name,
        exception_class=cls,
        message=msg,
        occurred_at=occurred_at,
        top_frames=build_frames(frame_lines, opts.max_frames),
        request_path=request_path,
        severity=severity_for(cls, opts.critical_classes),
        raw_excerpt=raw_text,
    ).finalize(max_message_chars=opts.max_message_chars, max_raw_chars=opts.max_raw_chars)


def _parse_json(line: str, occurred_at: datetime, source_name: str,
                opts: ParseOptions) -> ExceptionEvent | None:
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    lvl = str(obj.get("lvl") or obj.get("level") or "").upper()
    err = obj.get("err") or obj.get("error")
    if not err and lvl not in _ERR_LEVELS:
        return None
    cls = str(err) if err else "Sidekiq::Error"
    return ExceptionEvent(
        source_name=source_name,
        exception_class=cls,
        message=str(obj.get("msg") or obj.get("message") or ""),
        occurred_at=occurred_at,
        top_frames=[],
        severity=severity_for(cls, opts.critical_classes),
        raw_excerpt=line,
    ).finalize(max_message_chars=opts.max_message_chars, max_raw_chars=opts.max_raw_chars)
