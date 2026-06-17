"""Minimal Ollama HTTP client (local inference only).

Talks to the /api/chat endpoint with `format: json` so the model is constrained
to emit a JSON object. All failures raise OllamaError; callers are expected to
degrade gracefully (the system must keep working when the LLM is down).
"""

from __future__ import annotations

import json
import logging

import requests

log = logging.getLogger(__name__)


class OllamaError(Exception):
    pass


class OllamaClient:
    def __init__(self, base_url: str, model: str, timeout: int = 120, num_ctx: int = 8192) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_ctx = num_ctx

    def health(self) -> bool:
        try:
            resp = requests.get(f"{self.base_url}/api/tags", timeout=5)
            return resp.ok
        except requests.RequestException:
            return False

    def chat_json(self, system: str, user: str) -> dict:
        """Send a chat request constrained to JSON output; return the parsed dict."""
        payload = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.2, "num_ctx": self.num_ctx},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        try:
            resp = requests.post(
                f"{self.base_url}/api/chat", json=payload, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise OllamaError(f"Ollama request failed: {exc}") from exc

        if not resp.ok:
            raise OllamaError(f"Ollama HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            body = resp.json()
            content = body["message"]["content"]
        except (ValueError, KeyError) as exc:
            raise OllamaError(f"Unexpected Ollama response shape: {exc}") from exc

        try:
            return json.loads(content)
        except (json.JSONDecodeError, ValueError) as exc:
            raise OllamaError(f"Model did not return valid JSON: {content[:200]}") from exc
