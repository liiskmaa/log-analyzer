"""Message and stack-frame normalization.

The goal is to strip per-occurrence variability (ids, timestamps, addresses)
so that two occurrences of the *same* bug collapse to one fingerprint, while
two genuinely different bugs stay apart. Order of substitutions matters:
more specific patterns run before more general ones.
"""

from __future__ import annotations

import re

# Ordered list of (pattern, replacement). Specific -> general.
_SUBSTITUTIONS: list[tuple[re.Pattern[str], str]] = [
    # UUIDs
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    # ISO-8601 timestamps
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"), "<TS>"),
    # Dates and clock times on their own
    (re.compile(r"\b\d{4}[/-]\d{2}[/-]\d{2}\b"), "<DATE>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}\b"), "<TIME>"),
    # Email addresses
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "<EMAIL>"),
    # IPv4 (+optional port)
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    # Hex memory addresses / object ids
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<HEX>"),
    (re.compile(r"\b[0-9a-fA-F]{12,}\b"), "<HEX>"),
    # Quoted ids like 'id'=123 or "user_id"=>"42"
    (re.compile(r"(?<=[=:>])\s*['\"]?\d+['\"]?"), "<NUM>"),
    # Any remaining standalone integers of 2+ digits (ids, counts, line nos in prose)
    (re.compile(r"\b\d{2,}\b"), "<NUM>"),
]

_WS_RE = re.compile(r"\s+")


def normalize_message(message: str, max_chars: int = 2000) -> str:
    """Return a stable, de-identified form of an exception message."""
    if not message:
        return ""
    text = message
    for pattern, repl in _SUBSTITUTIONS:
        text = pattern.sub(repl, text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return text


# Match a Ruby/Rails backtrace frame:  path/to/file.rb:123:in `method'
_FRAME_RE = re.compile(
    r"""^\s*
        (?P<path>[^\s:][^:]*?\.\w+)      # file path ending in an extension
        :(?P<line>\d+)                   # :lineno
        (?::in\s+[`'"](?P<method>[^`'"]+)[`'"])?  # optional :in `method'
    """,
    re.VERBOSE,
)

def _signature_path(path: str) -> str:
    """Keep the last two path components.

    This drops the volatile install prefix (``/usr/local/lib/ruby/gems/3.2/``,
    the deploy's release timestamp dir, etc.) while preserving enough context to
    distinguish files. Combined with the dropped line number, the result is
    stable across deploys and across hosts.
    """
    parts = [p for p in path.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else path)


def parse_frame(line: str) -> dict[str, str] | None:
    """Parse a single backtrace line into {file, line, method, signature}.

    `signature` drops the line number (it shifts every deploy) and the install
    prefix, so it is stable across releases.
    """
    m = _FRAME_RE.match(line)
    if not m:
        return None
    path = m.group("path")
    method = m.group("method") or ""
    signature = _signature_path(path) + (f":{method}" if method else "")
    return {
        "file": path,
        "line": m.group("line"),
        "method": method,
        "signature": signature,
    }
