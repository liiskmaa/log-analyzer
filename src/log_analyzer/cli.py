"""Command-line entrypoint.

Subcommands map to the deployment units:
  migrate    apply DB migrations (run once at deploy)
  ingest     HTTP receiver for Fluent Bit records   (systemd service / container)
  aggregate  one aggregation pass + alerts          (systemd timer, ~10 min)
  analyze    one LLM analysis + summary post        (systemd timer, hourly)
  scheduler  run aggregate + analyze on intervals   (container-native timers)
  check      validate config + DB + Ollama connectivity
"""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .config import ConfigError, load_config
from .logging_setup import setup_logging

log = logging.getLogger("log_analyzer.cli")


def _load(args) -> "tuple":
    cfg = load_config(args.config)
    setup_logging(cfg.log_level)
    return cfg


def cmd_migrate(args) -> int:
    from .db import connect, run_migrations
    cfg = _load(args)
    conn = connect(cfg.database_dsn, cfg.statement_timeout_ms)
    try:
        applied = run_migrations(conn)
        print(f"Applied {len(applied)} migration(s): {applied or 'none'}")
    finally:
        conn.close()
    return 0


def cmd_ingest(args) -> int:
    from .ingest import IngestServer
    cfg = _load(args)
    return IngestServer(cfg).run()


def cmd_aggregate(args) -> int:
    from .db import connect
    from .aggregate import run_aggregation
    from .notify import SlackNotifier
    cfg = _load(args)
    conn = connect(cfg.database_dsn, cfg.statement_timeout_ms)
    try:
        result = run_aggregation(conn, cfg)
        notifier = SlackNotifier(cfg)
        sent = notifier.send_alerts(conn, result.candidates)
        print(f"events={result.events_processed} groups={result.groups_touched} "
              f"alerts_candidates={len(result.candidates)} alerts_sent={sent}")
    finally:
        conn.close()
    return 0


def cmd_analyze(args) -> int:
    from .db import connect
    from .llm import analyze
    from .notify import SlackNotifier
    cfg = _load(args)
    conn = connect(cfg.database_dsn, cfg.statement_timeout_ms)
    try:
        report = analyze(conn, cfg)
        if not args.no_notify:
            SlackNotifier(cfg).send_summary(report)
        print(f"source={report.source} groups={report.group_count} "
              f"critical={len(report.critical_issues)} spikes={len(report.spikes)}")
        print(report.summary)
    finally:
        conn.close()
    return 0


def cmd_scheduler(args) -> int:
    from .scheduler import PeriodicScheduler
    cfg = _load(args)
    return PeriodicScheduler(cfg).run()


def cmd_check(args) -> int:
    from .db import connect
    from .llm.ollama import OllamaClient
    cfg = _load(args)
    ok = True

    from .parsing import KNOWN_TYPES
    print(f"ingest: HTTP receiver binds {cfg.http_host}:{cfg.http_port}{cfg.http_path}"
          f" (token {'set' if cfg.http_token else 'NONE'})")
    print(f"        known source types: {', '.join(sorted(KNOWN_TYPES))}")
    for s in cfg.sources:
        if s.type not in KNOWN_TYPES:
            print(f"  - {s.name}: unknown type '{s.type}'")
            ok = False
        else:
            print(f"  - {s.name} ({s.type}) declared")

    try:
        conn = connect(cfg.database_dsn, cfg.statement_timeout_ms)
        conn.close()
        print("database: connected OK")
    except Exception as exc:
        print(f"database: FAILED ({exc})")
        ok = False

    if cfg.ollama_enabled:
        healthy = OllamaClient(cfg.ollama_base_url, cfg.ollama_model).health()
        print(f"ollama: {'reachable' if healthy else 'UNREACHABLE'} at {cfg.ollama_base_url}")
        # Ollama is optional at runtime, so do not fail the check on it.
    else:
        print("ollama: disabled")

    print(f"slack: {'enabled' if cfg.slack_enabled else 'disabled'}")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="log-analyzer", description=__doc__)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-c", "--config", default=None,
                   help="config path (default: $LA_CONFIG or /etc/log-analyzer/config.yml)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply database migrations").set_defaults(func=cmd_migrate)
    sub.add_parser("ingest", help="run the HTTP ingest receiver").set_defaults(func=cmd_ingest)
    sub.add_parser("aggregate", help="run one aggregation pass").set_defaults(func=cmd_aggregate)
    a = sub.add_parser("analyze", help="run one LLM analysis pass")
    a.add_argument("--no-notify", action="store_true", help="do not post the summary to Slack")
    a.set_defaults(func=cmd_analyze)
    sub.add_parser("scheduler", help="run aggregate + analyze on intervals").set_defaults(func=cmd_scheduler)
    sub.add_parser("check", help="validate config and connectivity").set_defaults(func=cmd_check)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
