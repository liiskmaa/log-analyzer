"""Record-parser tests. Parsers now receive the full, already-assembled raw text
of a single log record (as Fluent Bit's multiline parser delivers it)."""

from datetime import datetime, timezone

import pytest

from log_analyzer.parsing import ParseOptions, parse_record

OPTS = ParseOptions(critical_classes=frozenset({"ActiveRecord::StatementInvalid"}))
TS = datetime(2026, 6, 17, 10, 0, tzinfo=timezone.utc)

RAILS = (
    "[abc] NoMethodError (undefined method `name' for nil:NilClass):\n"
    "[abc]\n"
    "[abc] app/controllers/users_controller.rb:15:in `show'\n"
    "[abc] app/middleware/auth.rb:8:in `call'"
)


def test_rails_record_extracts_class_and_frames():
    e = parse_record("rails", RAILS, TS, "rails", OPTS)
    assert e is not None
    assert e.exception_class == "NoMethodError"
    assert e.top_frames[0]["signature"] == "controllers/users_controller.rb:show"
    assert e.content_hash and e.fingerprint
    # request path is not in the exception record under Fluent Bit (separate line)
    assert e.request_path is None


def test_rails_same_bug_same_fingerprint_different_hash():
    a = parse_record("rails", RAILS, TS, "rails", OPTS)
    b = parse_record("rails", RAILS.replace(":15:in", ":99:in"), TS, "rails", OPTS)
    assert a.fingerprint == b.fingerprint        # grouping is line-number-stable
    assert a.content_hash != b.content_hash      # dedup key tracks raw bytes


def test_rails_non_exception_returns_none():
    assert parse_record("rails", "[abc] Completed 200 OK in 5ms", TS, "rails", OPTS) is None


SIDEKIQ = (
    "2026-06-17T10:00:00.1Z 1 TID-abc WARN: RuntimeError: boom 42 times\n"
    "2026-06-17T10:00:00.1Z 1 TID-abc WARN: /app/jobs/hard_worker.rb:5:in `perform'\n"
    "2026-06-17T10:00:00.1Z 1 TID-abc WARN: /app/lib/runner.rb:9:in `run'"
)


def test_sidekiq_text_record():
    e = parse_record("sidekiq", SIDEKIQ, TS, "sidekiq", OPTS)
    assert e is not None
    assert e.exception_class == "RuntimeError"
    assert e.top_frames[0]["signature"] == "jobs/hard_worker.rb:perform"
    assert "<NUM>" in e.normalized_message


def test_sidekiq_json_record_critical():
    line = ('{"ts":"2026-06-17T10:00:00Z","lvl":"WARN","msg":"x",'
            '"err":"ActiveRecord::StatementInvalid"}')
    e = parse_record("sidekiq", line, TS, "sidekiq", OPTS)
    assert e is not None
    assert e.exception_class == "ActiveRecord::StatementInvalid"
    assert e.severity == "critical"


NGINX = ('2026/06/17 10:00:00 [error] 1#0: *5 connect() failed (111: Connection refused) '
         'while connecting to upstream, client: 1.2.3.4, request: "GET /api/x HTTP/1.1", host: "x"')
NGINX_WARN = '2026/06/17 10:00:00 [warn] 1#0: *6 something noisy'


def test_nginx_record_classifies_and_extracts_path():
    e = parse_record("nginx", NGINX, TS, "nginx", OPTS)
    assert e is not None
    assert e.exception_class == "Nginx::ConnectionRefused"
    assert e.request_path == "/api/x"


def test_nginx_warn_level_filtered():
    assert parse_record("nginx", NGINX_WARN, TS, "nginx", OPTS) is None


def test_unknown_type_raises():
    with pytest.raises(ValueError):
        parse_record("apache", "x", TS, "apache", OPTS)
