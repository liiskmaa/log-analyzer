"""Slack notifications: immediate alerts and the periodic summary.

Deduplication is enforced by the `alerts` table: each (fingerprint, alert_type,
bucket_hour) can only be inserted once, and we only post to Slack when our INSERT
actually created the row. This prevents alert storms when the aggregation worker
re-evaluates the same hour bucket on successive runs.

All Slack I/O is best-effort: a webhook failure is logged and swallowed so it can
never block aggregation or crash the worker.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import requests

from ..aggregate.worker import AlertCandidate
from ..config import Config
from ..db import transaction
from ..llm.analyzer import ReportResult
from ..parsing.base import SEVERITY_ORDER

log = logging.getLogger(__name__)


class SlackNotifier:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._min_rank = SEVERITY_ORDER.get(cfg.slack_min_severity, 1)

    def _enabled(self) -> bool:
        if not self.cfg.slack_enabled:
            return False
        if not self.cfg.slack_webhook_url:
            log.warning("Slack enabled but webhook_url is empty; skipping")
            return False
        return True

    def _post(self, text: str) -> bool:
        if not self._enabled():
            return False
        try:
            resp = requests.post(
                self.cfg.slack_webhook_url,
                json={"username": self.cfg.slack_username, "text": text},
                timeout=10,
            )
            if not resp.ok:
                log.warning("Slack webhook returned HTTP %s: %s", resp.status_code, resp.text[:200])
                return False
            return True
        except requests.RequestException as exc:
            log.warning("Slack post failed: %s", exc)
            return False

    # -- immediate alerts --------------------------------------------------

    def send_alerts(self, conn, candidates: list[AlertCandidate]) -> int:
        sent = 0
        for c in candidates:
            if SEVERITY_ORDER.get(c.severity, 1) < self._min_rank:
                continue
            bucket = c.bucket_hour or datetime.now(timezone.utc).replace(
                minute=0, second=0, microsecond=0
            )
            if not self._claim_alert(conn, c, bucket):
                continue  # already alerted (dedup)
            if self._post(_format_alert(c)):
                sent += 1
        if sent:
            log.info("Sent %d Slack alert(s)", sent)
        return sent

    def _claim_alert(self, conn, c: AlertCandidate, bucket: datetime) -> bool:
        """Insert the dedup row. Returns True only if this call created it."""
        with transaction(conn) as cur:
            cur.execute(
                """
                INSERT INTO alerts (fingerprint, alert_type, bucket_hour, payload)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (fingerprint, alert_type, bucket_hour) DO NOTHING
                """,
                (
                    c.fingerprint, c.alert_type, bucket,
                    _alert_payload(c),
                ),
            )
            return cur.rowcount == 1

    # -- summary -----------------------------------------------------------

    def send_summary(self, report: ReportResult) -> bool:
        return self._post(_format_summary(report))


def _alert_payload(c: AlertCandidate):
    from psycopg2.extras import Json
    return Json({
        "exception_class": c.exception_class,
        "count": c.count,
        "growth_pct": c.growth_pct,
        "severity": c.severity,
    })


def _format_alert(c: AlertCandidate) -> str:
    if c.alert_type == "new_critical":
        head = "🚨 *New critical exception*"
        detail = f"count={c.count}"
    else:
        head = "📈 *Exception spike*"
        growth = f"+{c.growth_pct:.0f}%" if c.growth_pct is not None else "?"
        detail = f"count={c.count} growth={growth} (prev {c.prev_count})"
    path = f"\n• path: `{c.request_path}`" if c.request_path else ""
    return (
        f"{head}\n"
        f"• `{c.exception_class}`\n"
        f"• {c.normalized_message[:300]}\n"
        f"• {detail}{path}\n"
        f"• fingerprint: `{c.fingerprint[:12]}`"
    )


def _format_summary(report: ReportResult) -> str:
    lines = [f"🧠 *Log summary* ({report.source}, model `{report.model}`)",
             report.summary]

    def section(title: str, items: list[dict]) -> None:
        if not items:
            return
        lines.append(f"\n*{title}:*")
        for it in items[:8]:
            fp = it.get("fingerprint", "")
            title_txt = it.get("title", "")
            reason = it.get("reason", "")
            lines.append(f"• `{fp}` {title_txt} — {reason}")

    section("Critical issues", report.critical_issues)
    section("Spikes / regressions", report.spikes)
    section("Likely deployment-related", report.deployment_related)
    return "\n".join(lines)
