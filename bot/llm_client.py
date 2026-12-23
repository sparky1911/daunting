"""Shared JSON-structured LLM client with cloud cascade, 5xx retry, and Ollama fallback."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
import time
from typing import Any, Callable
import urllib.error
import urllib.request


log = logging.getLogger("naukri-llm")

DEFAULT_CLOUD_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_CLOUD_MODELS = ("gemini-3.5-flash-lite", "gemma-4-31b-it")
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_OLLAMA_MODEL = "qwen3.5:4b"

CloudTransport = Callable[[str, str, dict[str, Any], int], dict[str, Any]]
OllamaTransport = Callable[[str, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class LLMResponse:
    """Validated JSON response paired with the model that produced it."""

    parsed: dict[str, Any]
    model_used: str


def strip_json_fences(raw: str) -> str:
    """Strip optional markdown code fences around JSON responses."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def default_ollama_transport(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        return post_json(url, payload, timeout=180)
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Ollama request failed at {url}: {exc}") from exc


def default_cloud_transport(
    url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: int = 30,
) -> dict[str, Any]:
    return post_json(url, payload, headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout)


class LLMClient:
    """Executes structured JSON completions across cloud fallbacks and local Ollama."""

    def __init__(
        self,
        cloud_api_url: str = DEFAULT_CLOUD_URL,
        cloud_api_key: str = "",
        cloud_models: tuple[str, ...] = DEFAULT_CLOUD_MODELS,
        cloud_timeout_seconds: int = 30,
        cloud_retry_delay: float = 2.0,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        ollama_model: str = DEFAULT_OLLAMA_MODEL,
        cloud_transport: CloudTransport | None = None,
        ollama_transport: OllamaTransport | None = None,
    ) -> None:
        self.cloud_api_url = cloud_api_url
        self.cloud_api_key = cloud_api_key.strip()
        self.cloud_models = tuple(cloud_models)
        self.cloud_timeout_seconds = cloud_timeout_seconds
        self.cloud_retry_delay = cloud_retry_delay
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model
        self._cloud_transport = cloud_transport or default_cloud_transport
        self._ollama_transport = ollama_transport or default_ollama_transport

    def complete_json(
        self,
        system_msg: str,
        user_msg: str,
        schema: dict[str, Any],
        schema_name: str = "structured_response",
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Try configured cloud models in order with 5xx retry, then fall back to Ollama."""
        if self.cloud_api_key and self.cloud_models:
            for model_name in self.cloud_models:
                try:
                    parsed = self._call_cloud_with_retry(
                        model_name=model_name,
                        system_msg=system_msg,
                        user_msg=user_msg,
                        schema=schema,
                        schema_name=schema_name,
                        temperature=temperature,
                    )
                    return LLMResponse(parsed=parsed, model_used=model_name)
                except Exception as exc:
                    log.warning("Cloud model %s failed (%s); falling back.", model_name, exc)

        parsed = self._call_ollama(system_msg, user_msg, schema, temperature)
        return LLMResponse(parsed=parsed, model_used=self.ollama_model)

    def _call_cloud_once(
        self,
        model_name: str,
        system_msg: str,
        user_msg: str,
        schema: dict[str, Any],
        schema_name: str,
        temperature: float,
    ) -> dict[str, Any]:
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
            "temperature": temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
        }
        try:
            resp = self._cloud_transport(self.cloud_api_url, self.cloud_api_key, payload, self.cloud_timeout_seconds)
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
            keys_hint = ", ".join(schema.get("required", ()))
            fallback_payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": f"{user_msg}\n\nReturn ONLY raw JSON with keys: {keys_hint}."},
                ],
                "temperature": temperature,
            }
            resp = self._cloud_transport(
                self.cloud_api_url,
                self.cloud_api_key,
                fallback_payload,
                self.cloud_timeout_seconds,
            )

        content = resp["choices"][0]["message"]["content"]
        return json.loads(strip_json_fences(content))

    def _call_cloud_with_retry(
        self,
        model_name: str,
        system_msg: str,
        user_msg: str,
        schema: dict[str, Any],
        schema_name: str,
        temperature: float,
    ) -> dict[str, Any]:
        for attempt in range(2):
            try:
                return self._call_cloud_once(model_name, system_msg, user_msg, schema, schema_name, temperature)
            except urllib.error.HTTPError as exc:
                if exc.code in (500, 502, 503, 504) and attempt == 0:
                    if self.cloud_retry_delay > 0:
                        time.sleep(self.cloud_retry_delay)
                    continue
                raise
            except TimeoutError:
                if attempt == 0:
                    if self.cloud_retry_delay > 0:
                        time.sleep(self.cloud_retry_delay)
                    continue
                raise
        raise RuntimeError(f"Cloud model {model_name} failed after retry")

    def _call_ollama(
        self,
        system_msg: str,
        user_msg: str,
        schema: dict[str, Any],
        temperature: float,
    ) -> dict[str, Any]:
        payload = {
            "model": self.ollama_model,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
            "stream": False,
            "think": False,
            "format": schema,
            "options": {"temperature": temperature},
        }
        raw_resp = self._ollama_transport(self.ollama_url, payload)
        content = raw_resp.get("message", {}).get("content", "{}")
        return json.loads(strip_json_fences(content))
