"""Record parser for Rails production.log exception blocks.

Fluent Bit's multiline parser assembles the block, so we receive the whole thing
as one raw string, e.g.:

    NoMethodError (undefined method `name' for nil:NilClass):

    app/controllers/users_controller.rb:15:in `show'
    app/middleware/auth.rb:8:in `call'

(possibly with leading "[request-id]" tags on each line). We extract the class,
message and top frames. The request path is generally NOT in this record -- it
lives on a separate "Started ..." line that Fluent Bit delivers as its own record
-- so request_path is best-effort here (see the Fluent Bit limitation in README).
"""

from __future__ import annotations

import re
from datetime import datetime

from .base import ExceptionEvent, ParseOptions, build_frames, severity_for
from .normalize import parse_frame

_TAG_RE = re.compile(r"^\s*((?:\[[^\]]*\]\s*)+)")
_HEADER_RE = re.compile(
    r"^(?P<cls>[A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)*) \((?P<msg>.*)\):?\s*$"
)
_STARTED_RE = re.compile(r'Started\s+[A-Z]+\s+"(?P<path>[^"]+)"')


def _strip_tags(line: str) -> str:
    m = _TAG_RE.match(line)
    return line[m.end():] if m else line


def parse(raw_text: str, occurred_at: datetime, source_name: str,
          opts: ParseOptions, request_path: str | None = None) -> ExceptionEvent | None:
    bodies = [_strip_tags(ln.rstrip()) for ln in raw_text.splitlines()]

    header_idx = -1
    cls = msg = ""
    for i, body in enumerate(bodies):
        m = _HEADER_RE.match(body)
        if m:
            header_idx, cls, msg = i, m.group("cls"), m.group("msg")
            break
    if header_idx < 0:
        return None  # not an exception record

    frames = build_frames(bodies[header_idx + 1:], opts.max_frames)

    if request_path is None:
        for body in bodies:
            sm = _STARTED_RE.search(body)
            if sm:
                request_path = sm.group("path")
                break

    return ExceptionEvent(
        source_name=source_name,
        exception_class=cls,
        message=msg,
        occurred_at=occurred_at,
        top_frames=frames,
        request_path=request_path,
        severity=severity_for(cls, opts.critical_classes),
        raw_excerpt=raw_text,
    ).finalize(max_message_chars=opts.max_message_chars, max_raw_chars=opts.max_raw_chars)
