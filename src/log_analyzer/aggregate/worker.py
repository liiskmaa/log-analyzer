"""Aggregation worker.

Runs on a timer (every 5-15 min). It pulls unaggregated events, folds them into
exception groups, maintains hourly counts with growth rates, and returns alert
candidates (new criticals / spikes) for the notification layer to deduplicate
and send.

Everything here is idempotent and restart-safe:
* events are claimed with FOR UPDATE SKIP LOCKED and marked `aggregated` in the
  same transaction, so a crash mid-batch simply leaves them unclaimed;
* group/hourly upserts are additive on conflict, so re-running never double
  counts already-aggregated rows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from psycopg2.extras import Json

from ..config import Config
from ..db import transaction
from ..parsing.base import SEVERITY_ORDER

log = logging.getLogger(__name__)


@dataclass
class AlertCandidate:
    alert_type: str          # new_critical | spike
    fingerprint: str
    exception_id: int
    exception_class: str
    normalized_message: str
    severity: str
    count: int
    bucket_hour: datetime | None = None
    growth_pct: float | None = None
    prev_count: int | None = None
    request_path: str | None = None


@dataclass
class AggregationResult:
    events_processed: int = 0
    groups_touched: int = 0
    candidates: list[AlertCandidate] = field(default_factory=list)


def run_aggregation(conn, cfg: Config, batch_size: int = 2000,
                    max_batches: int = 100) -> AggregationResult:
    result = AggregationResult()
    for _ in range(max_batches):
        batch = _process_one_batch(conn, cfg, batch_size)
        if batch is None:
            break
        result.events_processed += batch.events_processed
        result.groups_touched += batch.groups_touched
        result.candidates.extend(batch.candidates)
    if result.events_processed:
        log.info("Aggregated %d event(s) into %d group(s); %d alert candidate(s)",
                 result.events_processed, result.groups_touched, len(result.candidates))
    return result


def _process_one_batch(conn, cfg: Config, batch_size: int) -> AggregationResult | None:
    result = AggregationResult()
    with transaction(conn) as cur:
        cur.execute(
            """
            SELECT id, fingerprint, exception_class, normalized_message, message,
                   request_path, top_frames, severity, occurred_at, source_name
            FROM exception_events
            WHERE aggregated = FALSE
            ORDER BY id
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (batch_size,),
        )
        rows = cur.fetchall()
        if not rows:
            return None

        groups = _group_rows(rows)
        fp_to_id: dict[str, int] = {}

        for fp, g in groups.items():
            cur.execute(
                """
                INSERT INTO exceptions
                    (fingerprint, exception_class, normalized_message, sample_message,
                     sample_request_path, sample_frames, severity, sources,
                     first_seen, last_seen, total_count)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (fingerprint) DO UPDATE SET
                    last_seen   = GREATEST(exceptions.last_seen, EXCLUDED.last_seen),
                    first_seen  = LEAST(exceptions.first_seen, EXCLUDED.first_seen),
                    total_count = exceptions.total_count + EXCLUDED.total_count,
                    sources     = ARRAY(SELECT DISTINCT unnest(exceptions.sources || EXCLUDED.sources)),
                    severity    = CASE
                                    WHEN la_sev_rank(EXCLUDED.severity) > la_sev_rank(exceptions.severity)
                                    THEN EXCLUDED.severity ELSE exceptions.severity END,
                    sample_message      = EXCLUDED.sample_message,
                    sample_request_path = EXCLUDED.sample_request_path,
                    sample_frames       = EXCLUDED.sample_frames,
                    updated_at  = now()
                RETURNING id, total_count, (xmax = 0) AS was_insert
                """,
                (
                    fp, g["exception_class"], g["normalized_message"], g["sample_message"],
                    g["sample_request_path"], Json(g["sample_frames"]), g["severity"],
                    g["sources"], g["first_seen"], g["last_seen"], g["count"],
                ),
            )
            erow = cur.fetchone()
            exc_id = erow["id"]
            fp_to_id[fp] = exc_id
            result.groups_touched += 1

            # --- new-critical detection ---
            if erow["was_insert"]:
                is_critical_class = g["exception_class"] in cfg.critical_classes or g["severity"] == "critical"
                if is_critical_class or g["count"] >= cfg.new_critical_min_count:
                    result.candidates.append(AlertCandidate(
                        alert_type="new_critical",
                        fingerprint=fp,
                        exception_id=exc_id,
                        exception_class=g["exception_class"],
                        normalized_message=g["normalized_message"],
                        severity="critical" if is_critical_class else g["severity"],
                        count=g["count"],
                        request_path=g["sample_request_path"],
                    ))

            # --- hourly buckets + growth ---
            for bucket, bgroup in g["buckets"].items():
                spike = _upsert_hourly(cur, cfg, exc_id, bucket, bgroup)
                if spike is not None:
                    spike.fingerprint = fp
                    spike.exception_class = g["exception_class"]
                    spike.normalized_message = g["normalized_message"]
                    spike.severity = g["severity"]
                    result.candidates.append(spike)

        # Claim the batch.
        ids = [r["id"] for r in rows]
        cur.execute("UPDATE exception_events SET aggregated = TRUE WHERE id = ANY(%s)", (ids,))
        result.events_processed = len(ids)

    return result


def _group_rows(rows) -> dict:
    groups: dict[str, dict] = {}
    for r in rows:
        fp = r["fingerprint"]
        g = groups.get(fp)
        if g is None:
            g = groups[fp] = {
                "exception_class": r["exception_class"],
                "normalized_message": r["normalized_message"],
                "sample_message": r["message"],
                "sample_request_path": r["request_path"],
                "sample_frames": r["top_frames"],
                "severity": r["severity"],
                "sources": [],
                "first_seen": r["occurred_at"],
                "last_seen": r["occurred_at"],
                "count": 0,
                "buckets": {},
            }
        g["count"] += 1
        g["first_seen"] = min(g["first_seen"], r["occurred_at"])
        if r["occurred_at"] >= g["last_seen"]:
            g["last_seen"] = r["occurred_at"]
            # keep the most recent occurrence as the representative sample
            g["sample_message"] = r["message"]
            g["sample_request_path"] = r["request_path"]
            g["sample_frames"] = r["top_frames"]
        if SEVERITY_ORDER.get(r["severity"], 0) > SEVERITY_ORDER.get(g["severity"], 0):
            g["severity"] = r["severity"]
        if r["source_name"] not in g["sources"]:
            g["sources"].append(r["source_name"])
        bucket = r["occurred_at"].replace(minute=0, second=0, microsecond=0)
        b = g["buckets"].setdefault(bucket, {"count": 0, "sources": set()})
        b["count"] += 1
        b["sources"].add(r["source_name"])
    return groups


def _upsert_hourly(cur, cfg: Config, exc_id: int, bucket: datetime, bgroup: dict) -> AlertCandidate | None:
    cur.execute(
        """
        INSERT INTO hourly_exception_stats (exception_id, bucket_hour, count, sources)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT (exception_id, bucket_hour) DO UPDATE
            SET count   = hourly_exception_stats.count + EXCLUDED.count,
                sources = ARRAY(SELECT DISTINCT unnest(hourly_exception_stats.sources || EXCLUDED.sources)),
                updated_at = now()
        RETURNING count
        """,
        (exc_id, bucket, bgroup["count"], list(bgroup["sources"])),
    )
    new_count = cur.fetchone()["count"]

    # Growth vs previous hour.
    cur.execute(
        """
        SELECT count FROM hourly_exception_stats
        WHERE exception_id = %s AND bucket_hour = %s - interval '1 hour'
        """,
        (exc_id, bucket),
    )
    prev_row = cur.fetchone()
    prev_count = int(prev_row["count"]) if prev_row else 0
    growth_pct = ((new_count - prev_count) / prev_count * 100.0) if prev_count > 0 else None

    cur.execute(
        """
        UPDATE hourly_exception_stats
        SET prev_count = %s, growth_pct = %s
        WHERE exception_id = %s AND bucket_hour = %s
        """,
        (prev_count, growth_pct, exc_id, bucket),
    )

    if (growth_pct is not None and growth_pct >= cfg.spike_growth_pct
            and new_count >= cfg.spike_min_count):
        return AlertCandidate(
            alert_type="spike",
            fingerprint="",  # filled by caller
            exception_id=exc_id,
            exception_class="",
            normalized_message="",
            severity="warning",
            count=new_count,
            bucket_hour=bucket,
            growth_pct=growth_pct,
            prev_count=prev_count,
        )
    return None
