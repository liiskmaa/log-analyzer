"""Tests for the HTTP receiver's pure helpers: body parsing, timestamp parsing,
and Fluent-Bit-record -> ExceptionEvent extraction (no DB / no sockets)."""

import json
from datetime import timezone

from log_analyzer.ingest.http_server import _iter_records, _parse_ts, extract_events
from log_analyzer.parsing import ParseOptions

OPTS = ParseOptions(critical_classes=frozenset({"ActiveRecord::StatementInvalid"}))
KEYS = dict(text_key="log", ts_key="ts", source_name_key="source_name",
            source_type_key="source_type", opts=OPTS)


def test_iter_records_ndjson_and_array():
    a = {"log": "x", "source_type": "rails"}
    b = {"log": "y", "source_type": "nginx"}
    ndjson = json.dumps(a) + "\n" + json.dumps(b)
    assert list(_iter_records(ndjson)) == [a, b]
    array = json.dumps([a, b])
    assert list(_iter_records(array)) == [a, b]
    assert list(_iter_records("")) == []
    assert list(_iter_records("not json")) == []


def test_parse_ts_iso_z_offset_epoch_and_empty():
    assert _parse_ts("2026-06-17T10:00:00Z").tzinfo is not None
    assert _parse_ts("2026-06-17T10:00:00Z").astimezone(timezone.utc).hour == 10
    assert _parse_ts("2026-06-17T12:00:00+02:00").astimezone(timezone.utc).hour == 10
    assert _parse_ts(1750154400).timestamp() == 1750154400        # epoch number
    assert _parse_ts("1750154400").timestamp() == 1750154400      # epoch as string
    # empty / missing -> "now" (just assert it returns an aware datetime)
    assert _parse_ts("").tzinfo is not None
    assert _parse_ts(None).tzinfo is not None


def test_extract_events_maps_records_and_skips_unknown():
    body = "\n".join(json.dumps(r) for r in [
        {"log": "[a] NoMethodError (boom):\n[a] app/models/x.rb:1:in `go'",
         "ts": "2026-06-17T10:00:00Z", "source_name": "rails", "source_type": "rails"},
        {"log": "2026/06/17 10:00:00 [error] 1#0: *5 upstream timed out, request: \"GET /p HTTP/1.1\"",
         "ts": "2026-06-17T10:00:01Z", "source_name": "nginx", "source_type": "nginx"},
        {"log": "ignored", "source_type": "apache"},        # unknown type -> skipped
        {"log": "[a] Completed 200 OK", "source_type": "rails"},  # not an exception -> skipped
    ])
    received, events = extract_events(body, **KEYS)
    assert received == 4
    assert len(events) == 2
    classes = {e.exception_class for e in events}
    assert classes == {"NoMethodError", "Nginx::UpstreamTimeout"}
    # each event has the fields the INSERT relies on
    for e in events:
        assert e.content_hash and e.fingerprint and e.normalized_message is not None


def test_extract_events_source_name_defaults_to_type():
    body = json.dumps({"log": "RuntimeError (y):\n app/a.rb:1:in `z'", "source_type": "rails"})
    _, events = extract_events(body, **KEYS)
    assert events and events[0].source_name == "rails"
