"""Container-native scheduler.

systemd timers don't exist inside a container, so this single long-running
process replaces them: it runs the aggregation pass and the LLM analysis pass on
fixed intervals. Each tick is independent and wrapped so a failure (including a
dropped DB connection or a down Ollama) never kills the loop.

Used as `log-analyzer scheduler`. The native systemd timers remain the
recommended approach for a non-container install; this is their equivalent.
"""

from __future__ import annotations

import logging
import signal
import time

from .aggregate import run_aggregation
from .config import Config
from .db import connect
from .llm import analyze
from .notify import SlackNotifier

log = logging.getLogger(__name__)


class PeriodicScheduler:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._running = True
        self._conn = None

    def _stop(self, *_a) -> None:
        log.info("Shutdown signal received")
        self._running = False

    def _db(self):
        if self._conn is None or self._conn.closed:
            self._conn = connect(self.cfg.database_dsn, self.cfg.statement_timeout_ms)
        return self._conn

    def _tick_aggregate(self) -> None:
        result = run_aggregation(self._db(), self.cfg)
        sent = SlackNotifier(self.cfg).send_alerts(self._db(), result.candidates)
        log.info("aggregate: events=%d groups=%d alerts_sent=%d",
                 result.events_processed, result.groups_touched, sent)

    def _tick_analyze(self) -> None:
        report = analyze(self._db(), self.cfg)
        SlackNotifier(self.cfg).send_summary(report)
        log.info("analyze: source=%s groups=%d", report.source, report.group_count)

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)

        agg_every = max(10, self.cfg.schedule_aggregate_seconds)
        ana_every = max(30, self.cfg.schedule_analyze_seconds)
        log.info("Scheduler started (aggregate every %ds, analyze every %ds)",
                 agg_every, ana_every)

        next_agg = 0.0   # run both shortly after startup
        next_ana = 0.0
        while self._running:
            now = time.monotonic()
            if now >= next_agg:
                self._run_safely(self._tick_aggregate, "aggregate")
                next_agg = time.monotonic() + agg_every
            if now >= next_ana:
                self._run_safely(self._tick_analyze, "analyze")
                next_ana = time.monotonic() + ana_every

            # Sleep until the next due task (capped) in small slices for prompt SIGTERM.
            wait = max(0.0, min(next_agg, next_ana) - time.monotonic())
            slept = 0.0
            while self._running and slept < min(wait, 5.0):
                time.sleep(0.2)
                slept += 0.2

        if self._conn is not None and not self._conn.closed:
            self._conn.close()
        log.info("Scheduler stopped")
        return 0

    def _run_safely(self, fn, name: str) -> None:
        try:
            fn()
        except Exception:
            log.exception("Scheduled task '%s' failed; will retry next interval", name)
            # Drop a possibly-poisoned connection so the next tick reconnects.
            try:
                if self._conn is not None and not self._conn.closed:
                    self._conn.rollback()
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
