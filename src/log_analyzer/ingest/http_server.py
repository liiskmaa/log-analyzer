"""HTTP ingest receiver: accepts records forwarded by Fluent Bit.

Fluent Bit's `http` output POSTs records as either a JSON array or newline-
delimited JSON (`json_lines`); both are accepted. Each record is expected to
carry the assembled raw text, a source name, a source type, and a timestamp
(configurable keys). Records are parsed into ExceptionEvents and inserted with
ON CONFLICT DO NOTHING on (source_name, content_hash, occurred_at), which makes
Fluent Bit's at-least-once retries idempotent.

The server is threaded; each request borrows a pooled DB connection. It binds to
127.0.0.1 by default and supports an optional shared-secret token.
"""

from __future__ import annotations

import json
import logging
import signal
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from psycopg2.extras import Json
from psycopg2.pool import ThreadedConnectionPool

from ..config import Config
from ..db import transaction
from ..parsing import KNOWN_TYPES, ParseOptions, parse_record
from ..parsing.base import now_utc

log = logging.getLogger(__name__)


def _parse_ts(value) -> datetime:
    """Parse a Fluent Bit timestamp (ISO-8601 string or epoch number)."""
    if value is None or value == "":
        return now_utc()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        except ValueError:
            return now_utc()


def _iter_records(body: str):
    """Yield dict records from a JSON array or NDJSON body."""
    body = body.strip()
    if not body:
        return
    if body[0] == "[":
        try:
            arr = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict):
                    yield item
        return
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(item, dict):
            yield item


def extract_events(body: str, *, text_key: str, ts_key: str, source_name_key: str,
                   source_type_key: str, opts: ParseOptions):
    """Parse a request body into (records_received, [ExceptionEvent]). Pure / no I/O."""
    events = []
    received = 0
    for rec in _iter_records(body):
        received += 1
        raw_text = rec.get(text_key)
        stype = rec.get(source_type_key)
        sname = rec.get(source_name_key) or stype
        if not raw_text or stype not in KNOWN_TYPES:
            continue
        occurred_at = _parse_ts(rec.get(ts_key))
        try:
            ev = parse_record(str(stype), str(raw_text), occurred_at, str(sname), opts)
        except ValueError:
            continue
        if ev is not None:
            events.append(ev)
    return received, events


_INSERT_SQL = """
    INSERT INTO exception_events
        (source_name, content_hash, fingerprint, exception_class, message,
         normalized_message, request_path, top_frames, severity, occurred_at, raw_excerpt)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (source_name, content_hash, occurred_at) DO NOTHING
"""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # Silence the default stderr access log; we log selectively instead.
    def log_message(self, *_args) -> None:  # noqa: D401
        pass

    def _send(self, code: int, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        token = self.server.cfg.http_token
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            auth = auth[7:]
        return auth == token or self.headers.get("X-Auth-Token", "") == token

    def do_GET(self) -> None:
        # Health endpoint for `check` and load balancers.
        if self.path.rstrip("/") in ("/health", self.server.cfg.http_path.rstrip("/")):
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        srv = self.server
        if self.path.rstrip("/") != srv.cfg.http_path.rstrip("/"):
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return

        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0 or length > srv.cfg.http_max_body_bytes:
            self._send(413, {"error": "missing or oversized body"})
            return
        body = self.rfile.read(length).decode("utf-8", "replace")

        try:
            received, stored = srv.handle_records(body)
            self._send(200, {"received": received, "stored": stored})
        except Exception:
            log.exception("Failed handling ingest batch")
            self._send(500, {"error": "internal error"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: Config, pool: ThreadedConnectionPool):
        super().__init__((cfg.http_host, cfg.http_port), _Handler)
        self.cfg = cfg
        self.pool = pool
        self.opts = ParseOptions(
            critical_classes=frozenset(cfg.critical_classes),
            max_frames=cfg.max_frames,
            max_message_chars=cfg.max_message_chars,
            max_raw_chars=cfg.max_raw_excerpt_chars,
        )

    def handle_records(self, body: str) -> tuple[int, int]:
        cfg = self.cfg
        received, events = extract_events(
            body,
            text_key=cfg.record_text_key,
            ts_key=cfg.record_ts_key,
            source_name_key=cfg.record_source_name_key,
            source_type_key=cfg.record_source_type_key,
            opts=self.opts,
        )
        if not events:
            return received, 0

        conn = self.pool.getconn()
        try:
            stored = 0
            with transaction(conn) as cur:
                for ev in events:
                    cur.execute(_INSERT_SQL, (
                        ev.source_name, ev.content_hash, ev.fingerprint, ev.exception_class,
                        ev.message or None, ev.normalized_message, ev.request_path,
                        Json(ev.top_frames), ev.severity, ev.occurred_at, ev.raw_excerpt,
                    ))
                    stored += cur.rowcount
            return received, stored
        finally:
            self.pool.putconn(conn)


class IngestServer:
    """Owns the connection pool and the HTTP server lifecycle."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def run(self) -> int:
        cfg = self.cfg
        pool = ThreadedConnectionPool(1, 8, dsn=cfg.database_dsn)
        # Apply the statement timeout to each pooled connection.
        for _ in range(8):
            try:
                c = pool.getconn()
                with c.cursor() as cur:
                    cur.execute("SET statement_timeout = %s", (cfg.statement_timeout_ms,))
                c.commit()
                pool.putconn(c)
            except Exception:
                break

        httpd = _Server(cfg, pool)
        stop = threading.Event()

        def _stop(*_a):
            log.info("Shutdown signal received")
            stop.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
        t.start()
        log.info("Ingest HTTP receiver listening on http://%s:%s%s",
                 cfg.http_host, cfg.http_port, cfg.http_path)
        try:
            stop.wait()
        finally:
            httpd.shutdown()
            httpd.server_close()
            pool.closeall()
            log.info("Ingest receiver stopped")
        return 0
