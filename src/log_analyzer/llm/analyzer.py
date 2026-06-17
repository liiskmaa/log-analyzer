"""Build a structured snapshot of exception activity and ask Ollama to interpret it.

Hard rule: we NEVER send raw log lines to the model. The payload contains only
the de-identified normalized message, the exception class, counts, growth rates,
and frame *signatures* (file:method, no line numbers, no values). If Ollama is
unavailable or misbehaves, we fall back to a deterministic, rule-based summary
so notifications still go out.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from psycopg2.extras import Json

from ..config import Config
from ..db import transaction
from .ollama import OllamaClient, OllamaError

log = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are an SRE assistant analyzing aggregated exception statistics from a "
    "Rails/Sidekiq/Nginx production system. You receive ONLY structured, "
    "de-identified data (no raw logs). Identify the most important problems. "
    "Respond ONLY with a JSON object matching exactly this schema:\n"
    "{\n"
    '  "summary": "2-4 sentence human-readable overview",\n'
    '  "critical_issues": [{"fingerprint": "...", "title": "...", "reason": "..."}],\n'
    '  "spikes": [{"fingerprint": "...", "title": "...", "reason": "..."}],\n'
    '  "deployment_related": [{"fingerprint": "...", "title": "...", "reason": "..."}]\n'
    "}\n"
    "Use the provided fingerprints verbatim. Treat exceptions whose first_seen is "
    "within the window and that appear across many requests as deployment-related. "
    "Be concise and do not invent data."
)


@dataclass
class ReportResult:
    source: str                       # "ollama" | "fallback"
    model: str
    window_start: datetime
    window_end: datetime
    summary: str
    critical_issues: list[dict] = field(default_factory=list)
    spikes: list[dict] = field(default_factory=list)
    deployment_related: list[dict] = field(default_factory=list)
    group_count: int = 0


def _gather_window(conn, cfg: Config, window_hours: int) -> list[dict]:
    groups: list[dict] = []
    with transaction(conn) as cur:
        cur.execute(
            """
            SELECT id, fingerprint, exception_class, normalized_message, severity,
                   status, first_seen, last_seen, total_count, sample_frames, sample_request_path
            FROM exceptions
            WHERE last_seen >= now() - make_interval(hours => %s)
              AND status = 'open'
            ORDER BY (severity = 'critical') DESC, last_seen DESC, total_count DESC
            LIMIT %s
            """,
            (window_hours, cfg.ollama_max_groups),
        )
        rows = cur.fetchall()
        for r in rows:
            cur.execute(
                """
                SELECT bucket_hour, count, prev_count, growth_pct
                FROM hourly_exception_stats
                WHERE exception_id = %s
                  AND bucket_hour >= now() - make_interval(hours => %s)
                ORDER BY bucket_hour DESC
                LIMIT 4
                """,
                (r["id"], window_hours),
            )
            recent = [
                {
                    "hour": b["bucket_hour"].isoformat(),
                    "count": int(b["count"]),
                    "growth_pct": float(b["growth_pct"]) if b["growth_pct"] is not None else None,
                }
                for b in cur.fetchall()
            ]
            frames = [
                f.get("signature")
                for f in (r["sample_frames"] or [])
                if isinstance(f, dict) and f.get("signature")
            ][:3]
            groups.append({
                "fingerprint": r["fingerprint"][:12],
                "exception_class": r["exception_class"],
                "message": r["normalized_message"],   # de-identified only
                "severity": r["severity"],
                "first_seen": r["first_seen"].isoformat(),
                "last_seen": r["last_seen"].isoformat(),
                "total_count": int(r["total_count"]),
                "request_path": r["sample_request_path"],
                "top_frames": frames,
                "recent_hours": recent,
            })
    return groups


def analyze(conn, cfg: Config) -> ReportResult:
    window_hours = max(1, cfg.aggregate_lookback_minutes // 60)
    window_end = datetime.now(timezone.utc)
    groups = _gather_window(conn, cfg, window_hours)

    if not groups:
        result = ReportResult(
            source="fallback", model=cfg.ollama_model,
            window_start=window_end, window_end=window_end,
            summary="No open exceptions in the analysis window. System looks healthy.",
            group_count=0,
        )
        _store_report(conn, result, payload={"groups": []})
        return result

    payload = {"window_hours": window_hours, "groups": groups}

    result: ReportResult | None = None
    if cfg.ollama_enabled:
        client = OllamaClient(
            cfg.ollama_base_url, cfg.ollama_model, cfg.ollama_timeout, cfg.ollama_num_ctx
        )
        try:
            raw = client.chat_json(_SYSTEM_PROMPT, json.dumps(payload))
            result = ReportResult(
                source="ollama", model=cfg.ollama_model,
                window_start=window_end, window_end=window_end,
                summary=str(raw.get("summary", "")).strip() or _fallback_summary(groups),
                critical_issues=_as_list(raw.get("critical_issues")),
                spikes=_as_list(raw.get("spikes")),
                deployment_related=_as_list(raw.get("deployment_related")),
                group_count=len(groups),
            )
        except OllamaError as exc:
            log.warning("Ollama analysis failed, using deterministic fallback: %s", exc)

    if result is None:
        result = _build_fallback(cfg, groups, window_end)

    _store_report(conn, result, payload=payload)
    return result


def _build_fallback(cfg: Config, groups: list[dict], window_end: datetime) -> ReportResult:
    criticals = [g for g in groups if g["severity"] == "critical"
                 or g["exception_class"] in cfg.critical_classes]
    spikes = []
    for g in groups:
        for h in g["recent_hours"]:
            if (h["growth_pct"] is not None and h["growth_pct"] >= cfg.spike_growth_pct
                    and h["count"] >= cfg.spike_min_count):
                spikes.append(g)
                break
    return ReportResult(
        source="fallback", model=cfg.ollama_model,
        window_start=window_end, window_end=window_end,
        summary=_fallback_summary(groups),
        critical_issues=[_finding(g, "marked critical") for g in criticals[:10]],
        spikes=[_finding(g, "growth exceeded threshold") for g in spikes[:10]],
        deployment_related=[],
        group_count=len(groups),
    )


def _fallback_summary(groups: list[dict]) -> str:
    total = sum(g["total_count"] for g in groups)
    top = sorted(groups, key=lambda g: g["total_count"], reverse=True)[:3]
    top_str = ", ".join(f"{g['exception_class']} ({g['total_count']})" for g in top)
    return (f"{len(groups)} open exception group(s), {total} occurrence(s) in window. "
            f"Top: {top_str}.")


def _finding(g: dict, reason: str) -> dict:
    return {"fingerprint": g["fingerprint"], "title": g["exception_class"], "reason": reason}


def _as_list(value) -> list[dict]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    return []


def _store_report(conn, result: ReportResult, payload: dict) -> None:
    with transaction(conn) as cur:
        cur.execute(
            """
            INSERT INTO llm_reports (window_start, window_end, model, source, summary, payload)
            VALUES (%s,%s,%s,%s,%s,%s)
            """,
            (
                result.window_start, result.window_end, result.model, result.source,
                result.summary,
                Json({
                    "input": payload,
                    "critical_issues": result.critical_issues,
                    "spikes": result.spikes,
                    "deployment_related": result.deployment_related,
                }),
            ),
        )
