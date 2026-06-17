"""Record-parser dispatch: map a source `type` to its stateless parse function."""

from __future__ import annotations

from datetime import datetime

from . import nginx, rails, sidekiq
from .base import ExceptionEvent, ParseOptions, compute_fingerprint

_PARSERS = {
    "rails": rails.parse,
    "sidekiq": sidekiq.parse,
    "nginx": nginx.parse,
}

KNOWN_TYPES = frozenset(_PARSERS)


def parse_record(source_type: str, raw_text: str, occurred_at: datetime,
                 source_name: str, opts: ParseOptions,
                 request_path: str | None = None) -> ExceptionEvent | None:
    """Parse one raw log record into an ExceptionEvent, or None if not an exception.

    Raises ValueError for an unknown source_type.
    """
    try:
        fn = _PARSERS[source_type]
    except KeyError as exc:
        raise ValueError(
            f"Unknown source type '{source_type}'. Known: {', '.join(sorted(_PARSERS))}"
        ) from exc
    return fn(raw_text, occurred_at, source_name, opts, request_path)


__all__ = [
    "ExceptionEvent",
    "ParseOptions",
    "compute_fingerprint",
    "parse_record",
    "KNOWN_TYPES",
]
