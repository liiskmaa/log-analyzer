"""Shared types for the (stateless) record parsers.

Under the Fluent Bit model, multi-line assembly happens upstream: each parser is
handed the full, already-assembled raw text of one log record and returns a
single ExceptionEvent (or None if the record is not an exception we track).
There is no streaming state machine and no byte offsets -- idempotency comes from
`content_hash` (SHA-1 of the raw record) instead.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .normalize import normalize_message, parse_frame

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


@dataclass
class ParseOptions:
    """Limits + policy threaded through the record parsers."""
    critical_classes: frozenset[str] = frozenset()
    max_frames: int = 8
    max_message_chars: int = 2000
    max_raw_chars: int = 4000


@dataclass
class ExceptionEvent:
    source_name: str
    exception_class: str
    message: str
    occurred_at: datetime
    top_frames: list[dict[str, str]] = field(default_factory=list)
    request_path: str | None = None
    severity: str = "warning"
    raw_excerpt: str = ""
    content_hash: str = ""        # SHA-1 of raw_excerpt -> dedup key
    normalized_message: str = ""
    fingerprint: str = ""

    def finalize(self, *, max_message_chars: int, max_raw_chars: int) -> "ExceptionEvent":
        """Fill derived fields (normalized message, content hash, fingerprint)."""
        if self.occurred_at.tzinfo is None:
            self.occurred_at = self.occurred_at.replace(tzinfo=timezone.utc)
        self.message = (self.message or "").strip()
        self.normalized_message = normalize_message(self.message, max_message_chars)
        # Hash the full (untruncated) raw block before truncating it for storage.
        self.content_hash = hashlib.sha1(
            f"{self.source_name}\n{self.raw_excerpt}".encode("utf-8")
        ).hexdigest()
        if len(self.raw_excerpt) > max_raw_chars:
            self.raw_excerpt = self.raw_excerpt[:max_raw_chars] + "…"
        self.fingerprint = compute_fingerprint(
            self.exception_class, self.normalized_message, self.top_frames
        )
        return self


def compute_fingerprint(
    exception_class: str,
    normalized_message: str,
    top_frames: list[dict[str, str]],
) -> str:
    """Deterministic grouping key: class + normalized message + top frame sig."""
    frame_sig = ""
    for frame in top_frames:
        sig = frame.get("signature")
        if sig:
            frame_sig = sig
            break
    basis = f"{exception_class}\n{normalized_message}\n{frame_sig}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def build_frames(lines: list[str], max_frames: int) -> list[dict[str, str]]:
    """Parse and keep up to `max_frames` recognizable backtrace frames."""
    frames: list[dict[str, str]] = []
    for line in lines:
        frame = parse_frame(line)
        if frame:
            frames.append(frame)
            if len(frames) >= max_frames:
                break
    return frames


def severity_for(exception_class: str, critical_classes) -> str:
    return "critical" if exception_class in critical_classes else "warning"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
