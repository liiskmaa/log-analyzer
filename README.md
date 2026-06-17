# log-analyzer

**Local-first log intelligence for a Ruby on Rails stack.**

`log-analyzer` turns Rails, Sidekiq, and Nginx logs into grouped, queryable
exception intelligence. **[Fluent Bit](https://fluentbit.io)** tails the log
files (handling rotation, multi-line assembly, and restart-safe offsets) and
forwards exception records to a small local HTTP receiver, which normalizes and
**deterministically groups** them into PostgreSQL. A timer aggregates hourly
statistics with growth rates; another uses a **local LLM via
[Ollama](https://ollama.com)** to summarize what matters. The only optional
outbound dependency is a Slack webhook.

It runs on a **single Linux server** with **PostgreSQL as the only datastore** —
no Kafka, no Elasticsearch, no Kubernetes. Deterministic grouping happens first
and the LLM is strictly advisory: ingestion, aggregation, alerts, and storage all
keep working when Ollama is unavailable.

> 🟢 **New here / never used Docker?** Read
> **[GETTING_STARTED.md](GETTING_STARTED.md)** instead — a zero-experience,
> copy-paste walkthrough. This README is the dense reference.

---

## Table of contents

- [Why](#why)
- [Architecture](#architecture)
- [Data flow](#data-flow)
- [Correctness & delivery semantics](#correctness--delivery-semantics)
- [Grouping & normalization](#grouping--normalization)
- [Database schema](#database-schema)
- [Requirements](#requirements)
- [Run with Docker Compose](#run-with-docker-compose)
- [Installation (production, no containers)](#installation-production-no-containers)
- [Quickstart (local development)](#quickstart-local-development)
- [Fluent Bit](#fluent-bit)
- [HTTP ingest contract](#http-ingest-contract)
- [Configuration reference](#configuration-reference)
- [CLI reference](#cli-reference)
- [Scheduling & systemd](#scheduling--systemd)
- [LLM analysis (Ollama)](#llm-analysis-ollama)
- [Slack notifications](#slack-notifications)
- [Operations runbook](#operations-runbook)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Testing](#testing)
- [Project layout](#project-layout)
- [Limitations & assumptions](#limitations--assumptions)

---

## Why

Most error-tracking setups push raw logs to a cloud service or a heavyweight
search cluster — overkill for a single-server Rails app, and it ships your logs
(and their PII) off-box. `log-analyzer` keeps everything local:

- **Deterministic first, AI second.** Exceptions are grouped by a stable
  fingerprint in SQL. The LLM only ever sees aggregated, de-identified JSON — it
  never receives raw log lines.
- **Mature ingestion.** Fluent Bit handles tailing, rotation, multi-line
  assembly, on-disk buffering, and backpressure — battle-tested C instead of a
  hand-rolled tailer — and can also pick up systemd/syslog/container logs later.
- **Simple.** One database, a tiny stateless HTTP receiver, two timers, plain
  SQL. No distributed systems.

## Architecture

```
  ┌─────────────────────────────────────────────────────────────────────────┐
  │ Fluent Bit  (systemd: fluent-bit.service)                                 │
  │  tail rails/sidekiq/nginx  ─►  multiline assembly  ─►  grep (errors only)  │
  │  ─►  tag source_name/type  ─►  http output (NDJSON)                        │
  │  restart-safe via per-input SQLite `db` + filesystem buffer               │
  └───────────────────────────────────┬───────────────────────────────────────┘
                                       │ HTTP POST /ingest  (localhost:9881)
                                       ▼
        ┌───────────────────────┐
        │ ingest receiver       │   parse record → normalize → fingerprint
        │ (systemd service)     │   INSERT ... ON CONFLICT DO NOTHING
        └───────────┬───────────┘
                    │  exception_events  (idempotent via content_hash)
                    ▼
        ┌───────────────────────┐                         ┌──────────────────┐
        │ aggregate (timer ~10m)│ ── new critical /spike ─▶│ Slack (immediate │
        │ group → exceptions    │     (deduped via alerts) │ alerts)          │
        │ hourly stats + growth │                         └──────────────────┘
        └───────────┬───────────┘
                    │  exceptions, hourly_exception_stats
                    ▼
        ┌───────────────────────┐   structured JSON only   ┌──────────────────┐
        │ analyze (timer hourly)│ ───────────────────────▶ │ Ollama (local)   │
        │ build snapshot        │ ◀─────── findings ─────── │ qwen2.5/llama3.1 │
        └───────────┬───────────┘   (deterministic fallback if Ollama is down)
                    ▼
              Slack (hourly digest)
```

Deployment units:

| Unit                              | Type    | Cadence    | Responsibility                              |
|-----------------------------------|---------|------------|---------------------------------------------|
| `fluent-bit.service`              | daemon  | always-on  | tail → multiline → filter → POST records    |
| `log-analyzer-ingest.service`     | daemon  | always-on  | HTTP receiver: parse → normalize → store    |
| `log-analyzer-aggregate.timer`    | oneshot | ~10 min    | group events, hourly stats, immediate alerts|
| `log-analyzer-analyze.timer`      | oneshot | hourly     | LLM summary + Slack digest                  |

All processes communicate only through PostgreSQL (plus the localhost HTTP hop),
so each can crash and restart independently.

## Data flow

1. **Tail & assemble (Fluent Bit).** Each input tails a file with a SQLite `db`
   for restart-safe offsets and a custom multiline parser that stitches a
   backtrace into one record. A `grep` filter keeps only exception records; a
   `record_modifier` stamps `source_name`/`source_type`.
2. **Forward.** Fluent Bit's `http` output POSTs records as NDJSON to the
   receiver, retrying indefinitely (at-least-once).
3. **Parse & normalize (receiver).** Each record is dispatched to the matching
   stateless parser, which extracts class/message/frames, de-identifies the
   message, and computes a `fingerprint` and a `content_hash`.
4. **Store.** Events are inserted with
   `ON CONFLICT (source_name, content_hash, occurred_at) DO NOTHING`, making
   Fluent Bit retries idempotent.
5. **Aggregate.** On a timer, unprocessed events are claimed
   (`FOR UPDATE SKIP LOCKED`), folded into `exceptions` (one row per
   fingerprint), and counted into `hourly_exception_stats` with per-bucket growth
   vs. the previous hour. New-critical / spike **alert candidates** are returned.
6. **Alert.** Candidates are deduplicated through the `alerts` table and posted to
   Slack (respecting `min_severity`).
7. **Analyze.** Hourly, a compact JSON snapshot of open groups (de-identified) is
   sent to Ollama; the result is stored in `llm_reports` and posted to Slack. If
   Ollama fails, a rule-based summary is used.

## Correctness & delivery semantics

- **Restart-safe tailing (Fluent Bit).** Per-input `db` files track inode +
  offset, and `storage.type filesystem` buffers undelivered records on disk, so a
  restart of Fluent Bit *or* the receiver loses nothing in flight.
- **At-least-once delivery, idempotent storage.** Fluent Bit may re-send a record
  after a crash between read and ack. Each event carries
  `content_hash = SHA-1(source_name + raw_record)`, and the UNIQUE constraint on
  `(source_name, content_hash, occurred_at)` drops the duplicate. The only
  ambiguous case is two **byte-identical** occurrences within the **same
  sub-second timestamp**, which may under-count by one — acceptable for error
  aggregation, and documented.
- **Idempotent aggregation.** Events are claimed and marked `aggregated` in one
  transaction; group and hourly upserts are additive, so re-running never
  double-counts.
- **At-most-once alerts.** The `alerts` table enforces one alert per
  `(fingerprint, alert_type, bucket_hour)`.
- **Fail-safe LLM.** Ollama errors degrade to a deterministic summary; `analyze`
  still exits 0 so its timer is never marked failed.

> **Why not exactly-once?** The earlier native tailer keyed dedup on a byte
> offset (true exactly-once). Fluent Bit does not expose per-record offsets
> downstream, so we trade strict exactly-once for at-least-once + content-hash
> dedup in exchange for Fluent Bit's mature rotation/multiline/buffering.

## Grouping & normalization

Two occurrences of the *same* bug must collapse to one group; two different bugs
must not. We strip per-occurrence noise before hashing.

**Normalization** (`parsing/normalize.py`) replaces, in order: UUIDs → `<UUID>`,
ISO timestamps → `<TS>`, dates/times, emails → `<EMAIL>`, IPv4(+port) → `<IP>`,
hex/object addresses → `<HEX>`, quoted ids and standalone integers → `<NUM>`.

**Frame signature**: `app/models/order.rb:42:in \`total'` → `models/order.rb:total`
(last two path components + method, line number dropped). Stable across deploys
and hosts.

**Fingerprint** = `sha1(exception_class + normalized_message + top_frame_signature)`.

These two Rails occurrences produce the **same** fingerprint (different line
number and request path don't matter) but **different** `content_hash` (so both
are stored and counted):

```
NoMethodError (undefined method `name' for nil:NilClass):
  app/controllers/users_controller.rb:15:in `show'

NoMethodError (undefined method `name' for nil:NilClass):
  app/controllers/users_controller.rb:42:in `show'
```

## Database schema

`migrations/001_init.sql`. All timestamps are `timestamptz` (stored UTC). Applied
idempotently via `migrate`, tracked in `schema_migrations`.

| Table                    | Purpose | Key columns |
|--------------------------|---------|-------------|
| `exceptions`             | One row per grouped issue | `fingerprint` (unique), `exception_class`, `normalized_message`, `severity`, `status` (`open`/`resolved`/`ignored`), `sources[]`, `first_seen`, `last_seen`, `total_count` |
| `exception_events`       | Raw individual occurrences | `(source_name, content_hash, occurred_at)` unique, `fingerprint`, `top_frames` jsonb, `aggregated` |
| `hourly_exception_stats` | Aggregated counts per hour | PK `(exception_id, bucket_hour)`, `count`, `prev_count`, `growth_pct`, `sources[]` |
| `alerts`                 | Alert dedup ledger | unique `(fingerprint, alert_type, bucket_hour)` |
| `llm_reports`            | LLM/fallback summaries (audit) | `source` (`ollama`/`fallback`), `summary`, `payload` jsonb |

Tail offsets are owned by Fluent Bit (its `db` files), so there is **no**
`ingestion_state` table. A helper SQL function `la_sev_rank(text)` escalates
(never downgrades) a group's severity during upserts.

## Requirements

- Linux (x86-64 or arm64), **Python 3.10+**
- **PostgreSQL 13+**
- **[Fluent Bit](https://docs.fluentbit.io/manual/installation) ≥ 1.8** (for
  `multiline.parser` on the `tail` input)
- **Ollama** with a pulled model — `ollama pull qwen2.5` (default) or
  `ollama pull llama3.1`. Core to the workflow; the analyzer degrades to a
  deterministic summary only while Ollama is unreachable.
- *(optional)* a Slack incoming-webhook URL

Python deps (`requirements.txt`): `psycopg2-binary`, `PyYAML`, `requests`. The
HTTP receiver itself uses only the standard library.

## Run with Docker Compose

The whole stack is containerized: Postgres, the ingest receiver, the scheduler,
Fluent Bit, and the local AI (Ollama). Inside containers there are no systemd
timers, so a `scheduler` process runs the aggregate/analyze passes on intervals.

```bash
cp .env.example .env            # optional: set APP_LOG_DIR, Slack, password, etc.
docker compose up -d --build    # full stack, including the local AI
```

The first boot downloads the AI model (~5 GB) in the background; until it
finishes, the analyzer uses its deterministic fallback and then switches to the
AI automatically. On a host that genuinely can't run the model, opt out with:

```bash
OLLAMA_ENABLED=false docker compose up -d --scale ollama=0 --scale ollama-init=0
```

Services and how they wire up:

| Service | Image | Role |
|---------|-------|------|
| `postgres` | `postgres:16-alpine` | the only datastore (named volume `pgdata`) |
| `migrate` | built here | one-shot `log-analyzer migrate`, then exits; others wait on it |
| `ingest` | built here | `log-analyzer ingest` HTTP receiver, healthchecked on `/health` |
| `scheduler` | built here | `log-analyzer scheduler` — aggregate + analyze on intervals |
| `fluent-bit` | `fluent/fluent-bit:3.1` | tails `${APP_LOG_DIR}` → posts to `ingest` |
| `ollama` + `ollama-init` | `ollama/ollama` | local AI engine + one-shot model pull |

Startup ordering is enforced with health/`service_completed_successfully`
conditions: `postgres` (healthy) → `migrate` (done) → `ingest`/`scheduler` →
`fluent-bit`.

**Logs to ingest** come from `${APP_LOG_DIR}` (default `./sample-logs`, which
ships a few exceptions so the stack demonstrates itself). Point it at your real
log directory for production:

```bash
APP_LOG_DIR=/var/www/app/current/log docker compose up -d
```

The compose Fluent Bit config (`deploy/fluent-bit.docker.conf`) sets
`read_from_head on` so bundled/static files are read once — turn it off for live,
continuously-written logs.

```bash
# Watch it work
docker compose logs -f scheduler              # aggregate/analyze ticks
docker compose logs -f fluent-bit             # "HTTP status=200" = records shipped
docker compose exec postgres psql -U loganalyzer -d loganalyzer \
  -c "SELECT exception_class, severity, total_count FROM exceptions ORDER BY severity DESC;"

# Run a one-off pass manually
docker compose exec ingest log-analyzer aggregate
```

> Container config comes from `config/config.docker.yml` plus environment
> overrides in `docker-compose.yml` (`LA_DATABASE_DSN`, `LA_OLLAMA_*`,
> `LA_SLACK_*`, `LA_INGEST_HTTP_TOKEN`). The compose file's `schedule` intervals
> are demo-tuned (aggregate 60s / analyze 300s); raise them for real use. The
> ingest port is **not** published by default — uncomment the `ports:` block (and
> set `INGEST_TOKEN`) only if Fluent Bit runs outside the compose network.

## Installation (production, no containers)

Run on the same host as the Rails app (or anywhere that can read the log files
and reach Postgres).

```bash
# 1. Install Fluent Bit (see its docs) and PostgreSQL if not present.

# 2. Create the DB role + database (as the postgres superuser).
sudo -u postgres DB_NAME=loganalyzer DB_USER=loganalyzer DB_PASS='strong-password' \
     ./scripts/create_db.sh

# 3. Provision /opt/log-analyzer, a venv, /etc/log-analyzer/{config.yml,
#    fluent-bit.conf, parsers.conf}, and the systemd units (as root). Idempotent.
sudo ./scripts/setup.sh

# 4. Edit config + Fluent Bit log paths.
sudo "$EDITOR" /etc/log-analyzer/config.yml        # DSN, Slack, Ollama model, receiver port
sudo "$EDITOR" /etc/log-analyzer/fluent-bit.conf   # log file paths, receiver host/port/token

# 5. Migrate and validate (both the app and the Fluent Bit config).
sudo -u logan /opt/log-analyzer/.venv/bin/log-analyzer migrate
sudo -u logan /opt/log-analyzer/.venv/bin/log-analyzer check
sudo /opt/fluent-bit/bin/fluent-bit --dry-run -c /etc/log-analyzer/fluent-bit.conf

# 6. Enable everything (survives reboot via WantedBy + Persistent timers).
sudo systemctl enable --now log-analyzer-ingest.service   # HTTP receiver
sudo systemctl enable --now fluent-bit.service            # log shipper
sudo systemctl enable --now log-analyzer-aggregate.timer
sudo systemctl enable --now log-analyzer-analyze.timer
```

> **Log file permissions.** Fluent Bit must read your Rails/Sidekiq/Nginx logs.
> `fluent-bit.service` runs as `root` by default (typical for log shippers); to
> drop privileges, run it as a dedicated user with the right
> `SupplementaryGroups`. The `log-analyzer-ingest` receiver needs **no** file
> access — only loopback + Postgres.

## Quickstart (local development)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'

cp config/config.example.yml config/config.yml      # point DSN at a local DB
export LA_CONFIG=./config/config.yml

log-analyzer migrate
log-analyzer ingest            # HTTP receiver on 127.0.0.1:9881; Ctrl-C to stop

# In another shell, POST a Fluent-Bit-shaped record:
curl -s localhost:9881/ingest -d '{"log":"NoMethodError (boom):\n app/x.rb:1:in `go'\''","ts":"2026-06-17T10:00:00Z","source_name":"rails","source_type":"rails"}'
# -> {"received": 1, "stored": 1}

log-analyzer aggregate
log-analyzer analyze --no-notify
pytest -q                      # parsers, normalization, HTTP-ingest helpers
```

You can also run Fluent Bit locally against a sample file:
`fluent-bit -c deploy/fluent-bit.conf` (edit the paths first).

## Fluent Bit

Config lives in [`deploy/fluent-bit.conf`](deploy/fluent-bit.conf) and
[`deploy/parsers.conf`](deploy/parsers.conf) (installed to `/etc/log-analyzer/`).

- **Multiline parsers.** Rails/Sidekiq backtraces are *not* shaped like the
  built-in `ruby` parser expects (each physical line is tag/timestamp-prefixed),
  so `parsers.conf` defines custom regex multiline parsers `rails_exception` and
  `sidekiq_exception`. Nginx errors are single-line.
- **Filtering.** A `grep` filter per source forwards only records that look like
  exceptions, so the receiver isn't flooded with INFO lines.
- **Tagging.** A `record_modifier` adds `source_name` and `source_type` to each
  record; the receiver maps `source_type` → parser.
- **Delivery.** The `http` output sends NDJSON with `json_date_key ts` /
  `json_date_format iso8601` and `retry_limit false` (retry forever).
- **Restart safety.** Each input has a `db` (SQLite offsets) and
  `storage.type filesystem` for on-disk buffering.

> Always validate after editing: `fluent-bit --dry-run -c .../fluent-bit.conf`.
> The provided regexes target default Rails 5+/Sidekiq 6+/Nginx formats; adjust
> for heavily customized log formatters.

## HTTP ingest contract

The receiver exposes:

- `POST {path}` (default `/ingest`) — body is a JSON array **or** NDJSON of
  records. Returns `{"received": N, "stored": M}`.
- `GET /health` — `{"status":"ok"}`.

Each record uses these (configurable) keys:

| Key (default)   | Meaning |
|-----------------|---------|
| `log`           | The assembled raw record text. |
| `source_type`   | `rails` \| `sidekiq` \| `nginx` (selects the parser). |
| `source_name`   | Stable source label (defaults to `source_type`). |
| `ts`            | ISO-8601 or epoch timestamp (falls back to receive time). |

Records with an unknown `source_type`, no text, or that don't parse to an
exception are silently skipped (counted in `received`, not `stored`). An optional
shared secret (`ingest_http.token`) is accepted as `Authorization: Bearer <token>`
or `X-Auth-Token`.

## Configuration reference

Loaded from `--config`, then `$LA_CONFIG`, then `/etc/log-analyzer/config.yml`.
**Any leaf can be overridden** by `LA_<UPPER_SNAKE_PATH>` — e.g. `LA_DATABASE_DSN`,
`LA_OLLAMA_MODEL`, `LA_INGEST_HTTP_TOKEN`, `LA_SLACK_ENABLED=false`. See
[`config/config.example.yml`](config/config.example.yml).

### `database`
| Key | Default | Description |
|-----|---------|-------------|
| `dsn` | *(required)* | libpq connection string. Use a least-privilege role. |
| `statement_timeout_ms` | `30000` | Per-connection statement timeout. |

### `sources[]` (informational)
Declares the source types you forward, so `check` can validate them. Paths live in
`fluent-bit.conf`, not here. Each entry: `name`, `type` (`rails`/`sidekiq`/`nginx`).

### `ingest`
| Key | Default | Description |
|-----|---------|-------------|
| `max_frames` | `8` | Stack frames kept per event. |
| `max_message_chars` | `2000` | Truncate over-long messages. |
| `max_raw_excerpt_chars` | `4000` | Truncate the stored raw block. |

### `ingest_http`
| Key | Default | Description |
|-----|---------|-------------|
| `host` | `127.0.0.1` | Bind address. Use `0.0.0.0` only with a token + firewall. |
| `port` | `9881` | Listen port (match Fluent Bit's `http` output). |
| `path` | `/ingest` | POST path. |
| `token` | `""` | Optional shared secret (Bearer / `X-Auth-Token`). |
| `max_body_bytes` | `16777216` | Reject larger request bodies. |
| `record_text_key` | `log` | JSON key holding the raw record text. |
| `record_ts_key` | `ts` | JSON key holding the timestamp. |
| `record_source_name_key` | `source_name` | JSON key for the source label. |
| `record_source_type_key` | `source_type` | JSON key selecting the parser. |

### `aggregate`
| Key | Default | Description |
|-----|---------|-------------|
| `lookback_minutes` | `180` | Window used for the LLM snapshot and growth context. |

### `ollama`
| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `true` | `false` skips the LLM (always uses the fallback summary). |
| `base_url` | `http://localhost:11434` | Ollama HTTP endpoint. |
| `model` | `qwen2.5` | Must be pulled first. `llama3.1` also works well. |
| `timeout_seconds` | `120` | Request timeout. |
| `max_groups` | `40` | Cap on exception groups sent to the model. |
| `num_ctx` | `8192` | Context window passed to Ollama. |

### `thresholds`
| Key | Default | Description |
|-----|---------|-------------|
| `spike_growth_pct` | `100` | Growth vs. previous hour that counts as a spike. |
| `spike_min_count` | `10` | Minimum hourly count before a spike can fire. |
| `new_critical_min_count` | `5` | A brand-new fingerprint reaching this count alerts as critical. |
| `critical_classes` | *(list)* | Exception classes always treated as critical. |

### `slack`
| Key | Default | Description |
|-----|---------|-------------|
| `enabled` | `false` | Master switch for Slack output. |
| `webhook_url` | `""` | Incoming-webhook URL. **Keep the config file `chmod 640`.** |
| `min_severity` | `warning` | Suppress posts below this (`info` < `warning` < `critical`). |
| `username` | `log-analyzer` | Display name on posts. |

### `logging`
| Key | Default | Description |
|-----|---------|-------------|
| `level` | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`. Logs to stderr → journald. |

## CLI reference

`log-analyzer <command>` (or `python -m log_analyzer <command>`). Global:
`-c/--config PATH`, `--version`.

| Command | Description |
|---------|-------------|
| `migrate` | Apply pending DB migrations. Idempotent. |
| `ingest` | Run the HTTP ingest receiver (the systemd service). |
| `aggregate` | One aggregation pass + immediate alerts (the 10-min timer). |
| `analyze [--no-notify]` | One LLM analysis pass + digest (the hourly timer). |
| `scheduler` | Long-running loop that runs `aggregate` + `analyze` on intervals — the container-native replacement for the systemd timers. |
| `check` | Validate config, source types, DB connectivity, Ollama health, receiver binding. |

## Scheduling & systemd

Unit files in `systemd/`, installed by `setup.sh`:

- `fluent-bit.service` — log shipper; `Restart=always`.
- `log-analyzer-ingest.service` — HTTP receiver; `Restart=always`.
- `log-analyzer-aggregate.timer` — `OnUnitActiveSec=10min`, `Persistent=true`.
- `log-analyzer-analyze.timer` — `OnCalendar=hourly`, `Persistent=true`.

`Persistent=true` runs a missed timer once on boot, so windows are never silently
skipped. `systemctl list-timers 'log-analyzer-*'` shows next/last runs.

## LLM analysis (Ollama)

`analyze` builds a **structured, de-identified** snapshot and sends it to Ollama's
`/api/chat` with `format: json`. **Raw log text is never sent** — only class,
normalized message, counts, growth, and frame signatures.

Input (per group, trimmed):

```json
{
  "window_hours": 3,
  "groups": [{
    "fingerprint": "a1b2c3d4e5f6",
    "exception_class": "ActiveRecord::StatementInvalid",
    "message": "PG::UndefinedColumn: ERROR: column does not exist",
    "severity": "critical",
    "first_seen": "2026-06-17T10:03:00+00:00",
    "last_seen": "2026-06-17T10:59:00+00:00",
    "total_count": 37,
    "top_frames": ["models/order.rb:total"],
    "recent_hours": [{"hour": "2026-06-17T10:00:00+00:00", "count": 37, "growth_pct": 270.0}]
  }]
}
```

Required model reply:

```json
{
  "summary": "2-4 sentence overview",
  "critical_issues":    [{"fingerprint": "...", "title": "...", "reason": "..."}],
  "spikes":             [{"fingerprint": "...", "title": "...", "reason": "..."}],
  "deployment_related": [{"fingerprint": "...", "title": "...", "reason": "..."}]
}
```

If Ollama is unreachable, times out, or returns invalid JSON, a **deterministic**
fallback summary is used. Every report (LLM or fallback) is persisted to
`llm_reports`.

## Slack notifications

- **Immediate alerts** (aggregate job): `🚨 New critical exception` and
  `📈 Exception spike`, deduplicated per `(fingerprint, alert_type, hour)`.
- **Hourly digest** (analyze job): summary + critical/spike/deployment findings.

Set `slack.enabled: true` and a `webhook_url`; `min_severity` gates which alerts
post (spikes are `warning`-level).

## Operations runbook

```bash
# Health & status
log-analyzer check
systemctl status fluent-bit log-analyzer-ingest
journalctl -u fluent-bit -f
journalctl -u log-analyzer-ingest -f
journalctl -u log-analyzer-aggregate --since '1 hour ago'
systemctl list-timers 'log-analyzer-*'

# Is the receiver up?
curl -s localhost:9881/health      # {"status":"ok"}
```

**Backfill an existing log:** add `read_from_head on` to the relevant Fluent Bit
`[INPUT]` (and remove/rename its `db` so it re-reads from the top), then restart
`fluent-bit`. Re-ingest is safe — `content_hash` dedups anything already stored.

**Re-scan a source from scratch:** stop `fluent-bit`, delete that input's `db`
file under `/var/lib/fluent-bit/`, restart. (Combine with `read_from_head` to pull
history.)

**Resolve or mute a group** (removes it from LLM snapshots):

```sql
UPDATE exceptions SET status = 'resolved' WHERE fingerprint = '...';
UPDATE exceptions SET status = 'ignored'  WHERE exception_class = 'SomeNoisyError';
```

**Inspect state:**

```sql
SELECT exception_class, severity, total_count, last_seen
FROM exceptions WHERE status = 'open' ORDER BY last_seen DESC LIMIT 20;

SELECT e.exception_class, h.bucket_hour, h.count, h.growth_pct
FROM hourly_exception_stats h JOIN exceptions e ON e.id = h.exception_id
ORDER BY h.bucket_hour DESC LIMIT 20;
```

**Retention** (optional cron):
`DELETE FROM exception_events WHERE aggregated AND created_at < now() - interval '30 days';`

## Security

- **Secrets**: the Slack webhook lives in the config file — `setup.sh` installs it
  `chmod 640 root:logan`. Prefer `LA_SLACK_WEBHOOK_URL` / `LA_DATABASE_DSN` env
  vars in locked-down environments.
- **Receiver exposure**: binds `127.0.0.1` by default. If Fluent Bit runs on
  another host, bind to a private interface, set `ingest_http.token`, and
  firewall the port. The systemd unit sets `IPAddressAllow=localhost`.
- **Least privilege**: the DB role needs only DML on the app tables; the receiver
  runs as the unprivileged `logan` user with systemd hardening
  (`ProtectSystem=strict`, `NoNewPrivileges`, `PrivateTmp`, `ProtectHome`).
- **No raw logs leave the box.** Only normalized, structured data reaches the
  local Ollama instance; nothing is sent to any third party except your Slack
  webhook.

## Troubleshooting

| Symptom | Likely cause / fix |
|---------|--------------------|
| Fluent Bit won't start | `fluent-bit --dry-run -c .../fluent-bit.conf`; check `parsers_file` path and regex escaping. |
| No records arriving | `journalctl -u fluent-bit`; verify log `path`, that the `grep` filter isn't dropping everything, and `curl localhost:9881/health`. |
| `received` > 0 but `stored` 0 | Records didn't parse as exceptions, or are duplicates (dedup). Check `source_type` matches a known parser. |
| Multi-line backtraces split | The custom multiline regex didn't match your log format — adjust `deploy/parsers.conf`. |
| Sidekiq frames missing | Sidekiq lines are timestamp-prefixed; ensure `multiline.parser sidekiq_exception` is set on that input. |
| Rails `request_path` always null | Expected — the path is on a separate log line Fluent Bit delivers independently (see Limitations). |
| `ollama: UNREACHABLE` | Ollama down / wrong `base_url`; analysis falls back automatically. `ollama serve` + `ollama pull <model>`. |
| 401 from receiver | `ingest_http.token` set but Fluent Bit isn't sending the matching `Authorization` header. |

## Testing

```bash
pip install -e '.[dev]'
pytest -q
```

Covers message normalization, frame-signature stability, all three record parsers
(including Sidekiq JSON and Nginx level filtering), and the HTTP receiver's pure
helpers — body parsing (NDJSON + array), timestamp parsing (ISO/offset/epoch), and
record→event extraction including idempotency-key (`content_hash`) behavior.

## Project layout

```
log-analyzer/
├── docker-compose.yml             # full containerized stack
├── Dockerfile                     # app image (migrate / ingest / scheduler)
├── .env.example                   # compose env (APP_LOG_DIR, password, Slack, …)
├── sample-logs/                   # demo Rails/Sidekiq/Nginx logs for compose
├── config/
│   ├── config.example.yml         # annotated app config template (bare-metal)
│   └── config.docker.yml          # config baked for compose (+ env overrides)
├── deploy/
│   ├── fluent-bit.conf            # bare-metal: tail + multiline + http output
│   ├── fluent-bit.docker.conf     # compose: posts to the `ingest` service
│   └── parsers.conf               # custom rails/sidekiq multiline parsers
├── migrations/001_init.sql        # schema (idempotent, tracked)
├── scripts/                       # create_db.sh, setup.sh (bare-metal install)
├── systemd/                       # fluent-bit + ingest services, aggregate/analyze timers
├── src/log_analyzer/
│   ├── cli.py                     # migrate / ingest / aggregate / analyze / scheduler / check
│   ├── config.py                  # YAML + env-override loader
│   ├── db.py                      # connection + migration runner
│   ├── scheduler.py               # interval loop (container-native timers)
│   ├── ingest/http_server.py      # threaded HTTP receiver (+ extract_events)
│   ├── parsing/                   # rails / sidekiq / nginx record parsers + normalize
│   ├── aggregate/                 # grouping, hourly stats, growth, alert candidates
│   ├── llm/                       # Ollama client + analyzer (+ fallback)
│   └── notify/                    # Slack alerts + digest (deduped)
└── tests/                         # parsers, normalization, http-ingest helpers
```

## Limitations & assumptions

- **Rails `request_path` is best-effort.** Fluent Bit delivers the exception
  backtrace and the `Started GET "/path"` line as *separate* records, so the path
  is usually unavailable on the exception event (it *is* available for Nginx,
  which logs it on the same line). Correlating would require stateful Fluent Bit
  filtering keyed by request id — out of scope.
- **At-least-once, not exactly-once.** See
  [delivery semantics](#correctness--delivery-semantics). Byte-identical events in
  the same sub-second can under-count by one.
- **Log timestamps are treated as UTC.** Configure apps and Nginx to log UTC, or
  adjust the parsers.
- **Parsers target default formats** (Rails 5+, Sidekiq 6+, standard Nginx error
  log) and the multiline regexes in `deploy/parsers.conf` assume them.
- Single-node by design — horizontal scaling is an explicit non-goal (though
  Fluent Bit on multiple hosts can forward to one receiver).
```
