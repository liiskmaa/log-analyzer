"""Configuration loading.

Config comes from a YAML file (default /etc/log-analyzer/config.yml, overridable
with --config or the LA_CONFIG env var). Any leaf value may additionally be
overridden by an env var named LA_<UPPER_SNAKE_PATH>, e.g. LA_DATABASE_DSN or
LA_OLLAMA_MODEL. This keeps secrets out of the file in containerized setups.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = "/etc/log-analyzer/config.yml"


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


@dataclass(frozen=True)
class SourceConfig:
    name: str
    type: str
    path: str = ""   # informational only; Fluent Bit owns the actual file paths


@dataclass(frozen=True)
class Config:
    raw: dict[str, Any]
    sources: list[SourceConfig] = field(default_factory=list)

    # --- typed accessors with safe defaults -------------------------------

    @property
    def database_dsn(self) -> str:
        return self._req("database", "dsn")

    @property
    def statement_timeout_ms(self) -> int:
        return int(self._get("database", "statement_timeout_ms", default=30000))

    @property
    def max_frames(self) -> int:
        return int(self._get("ingest", "max_frames", default=8))

    @property
    def max_message_chars(self) -> int:
        return int(self._get("ingest", "max_message_chars", default=2000))

    @property
    def max_raw_excerpt_chars(self) -> int:
        return int(self._get("ingest", "max_raw_excerpt_chars", default=4000))

    # --- HTTP receiver (Fluent Bit -> log-analyzer) -----------------------

    @property
    def http_host(self) -> str:
        return str(self._get("ingest_http", "host", default="127.0.0.1"))

    @property
    def http_port(self) -> int:
        return int(self._get("ingest_http", "port", default=9881))

    @property
    def http_path(self) -> str:
        return str(self._get("ingest_http", "path", default="/ingest"))

    @property
    def http_token(self) -> str:
        # Optional shared secret; Fluent Bit sends it as a Bearer token / header.
        return str(self._get("ingest_http", "token", default="") or "")

    @property
    def http_max_body_bytes(self) -> int:
        return int(self._get("ingest_http", "max_body_bytes", default=16 * 1024 * 1024))

    @property
    def record_text_key(self) -> str:
        return str(self._get("ingest_http", "record_text_key", default="log"))

    @property
    def record_ts_key(self) -> str:
        return str(self._get("ingest_http", "record_ts_key", default="ts"))

    @property
    def record_source_name_key(self) -> str:
        return str(self._get("ingest_http", "record_source_name_key", default="source_name"))

    @property
    def record_source_type_key(self) -> str:
        return str(self._get("ingest_http", "record_source_type_key", default="source_type"))

    @property
    def aggregate_lookback_minutes(self) -> int:
        return int(self._get("aggregate", "lookback_minutes", default=180))

    # --- scheduler (container-native replacement for systemd timers) -------

    @property
    def schedule_aggregate_seconds(self) -> int:
        return int(self._get("schedule", "aggregate_seconds", default=600))

    @property
    def schedule_analyze_seconds(self) -> int:
        return int(self._get("schedule", "analyze_seconds", default=3600))

    @property
    def ollama_enabled(self) -> bool:
        return bool(self._get("ollama", "enabled", default=True))

    @property
    def ollama_base_url(self) -> str:
        return str(self._get("ollama", "base_url", default="http://localhost:11434"))

    @property
    def ollama_model(self) -> str:
        return str(self._get("ollama", "model", default="qwen2.5"))

    @property
    def ollama_timeout(self) -> int:
        return int(self._get("ollama", "timeout_seconds", default=120))

    @property
    def ollama_max_groups(self) -> int:
        return int(self._get("ollama", "max_groups", default=40))

    @property
    def ollama_num_ctx(self) -> int:
        return int(self._get("ollama", "num_ctx", default=8192))

    @property
    def spike_growth_pct(self) -> float:
        return float(self._get("thresholds", "spike_growth_pct", default=100))

    @property
    def spike_min_count(self) -> int:
        return int(self._get("thresholds", "spike_min_count", default=10))

    @property
    def new_critical_min_count(self) -> int:
        return int(self._get("thresholds", "new_critical_min_count", default=5))

    @property
    def critical_classes(self) -> set[str]:
        val = self._get("thresholds", "critical_classes", default=[]) or []
        return set(val)

    @property
    def slack_enabled(self) -> bool:
        return bool(self._get("slack", "enabled", default=False))

    @property
    def slack_webhook_url(self) -> str:
        return str(self._get("slack", "webhook_url", default="") or "")

    @property
    def slack_min_severity(self) -> str:
        return str(self._get("slack", "min_severity", default="warning"))

    @property
    def slack_username(self) -> str:
        return str(self._get("slack", "username", default="log-analyzer"))

    @property
    def log_level(self) -> str:
        return str(self._get("logging", "level", default="INFO"))

    # --- internals --------------------------------------------------------

    def _get(self, *path: str, default: Any = None) -> Any:
        env_key = "LA_" + "_".join(p.upper() for p in path)
        if env_key in os.environ:
            return _coerce_env(os.environ[env_key], default)
        node: Any = self.raw
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node

    def _req(self, *path: str) -> Any:
        val = self._get(*path, default=None)
        if val in (None, ""):
            raise ConfigError(f"Missing required config: {'.'.join(path)}")
        return val


def _coerce_env(value: str, default: Any) -> Any:
    """Coerce an env-var string toward the type of the default value."""
    if isinstance(default, bool):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(value)
        except ValueError:
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except ValueError:
            return default
    return value


def load_config(path: str | None = None) -> Config:
    path = path or os.environ.get("LA_CONFIG", DEFAULT_CONFIG_PATH)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Config root must be a mapping: {path}")

    sources = []
    for entry in raw.get("sources", []) or []:
        try:
            sources.append(
                SourceConfig(name=entry["name"], type=entry["type"],
                             path=entry.get("path", ""))
            )
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"Invalid source entry: {entry!r}") from exc

    cfg = Config(raw=raw, sources=sources)
    # Touch the required field early so misconfig fails fast on startup.
    _ = cfg.database_dsn
    return cfg
