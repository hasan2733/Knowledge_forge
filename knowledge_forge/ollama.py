"""Local models through an Ollama server (``LLM_PROVIDER=ollama``).

Mirrors the small public surface of :mod:`knowledge_forge.gemini` that the rest of the app uses:
``generate``, ``generate_stream`` and ``embed``. Nothing leaves the machine except calls to
``OLLAMA_URL`` (``http://localhost:11434`` by default).
"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator

import requests

from knowledge_forge.config import get_settings
from knowledge_forge.errors import ConfigurationError, LLMError

logger = logging.getLogger(__name__)


def _url(path: str) -> str:
    return get_settings().ollama_url.rstrip("/") + path


def _post(path: str, payload: dict, stream: bool = False) -> requests.Response:
    settings = get_settings()
    try:
        resp = requests.post(_url(path), json=payload, stream=stream, timeout=settings.gemini_timeout_seconds)
    except requests.ConnectionError as exc:
        raise ConfigurationError(
            f"Can't reach Ollama at {settings.ollama_url}. Start it with 'ollama serve', or set OLLAMA_URL."
        ) from exc
    except requests.Timeout as exc:
        raise LLMError("The local model took too long to answer. Try a smaller model.") from exc
    if resp.status_code == 404:
        model = payload.get("model", "")
        raise ConfigurationError(f"Ollama has no model '{model}'. Run 'ollama pull {model}' first.")
    if resp.status_code >= 400:
        raise LLMError(f"Ollama returned HTTP {resp.status_code}.")
    return resp


def _messages(contents, system: str | None) -> list[dict]:
    if not isinstance(contents, str):
        raise ConfigurationError("Audio, video and image sources need Gemini. Local models take text only.")
    msgs = [{"role": "system", "content": system}] if system else []
    return msgs + [{"role": "user", "content": contents}]


def _options() -> dict:
    settings = get_settings()
    opts: dict = {"temperature": settings.llm_temperature}
    if settings.llm_max_output_tokens:
        opts["num_predict"] = settings.llm_max_output_tokens
    return opts


def generate(contents, system: str | None = None, json_mode: bool = False) -> str:
    payload = {"model": get_settings().ollama_model, "messages": _messages(contents, system), "stream": False,
               "options": _options()}
    if json_mode:
        payload["format"] = "json"
    try:
        text = (_post("/api/chat", payload).json().get("message") or {}).get("content", "").strip()
    except ValueError as exc:
        raise LLMError("Ollama returned a response that was not JSON.") from exc
    if not text:
        raise LLMError("The model returned an empty response.")
    return text


def generate_stream(contents, system: str | None = None) -> Iterator[str]:
    payload = {"model": get_settings().ollama_model, "messages": _messages(contents, system), "stream": True,
               "options": _options()}
    resp = _post("/api/chat", payload, stream=True)
    with resp:
        for line in resp.iter_lines():
            if not line:
                continue
            try:
                part = json.loads(line)
            except ValueError:
                continue
            if part.get("error"):
                raise LLMError("The local model stopped with an error.")
            text = (part.get("message") or {}).get("content")
            if text:
                yield text
            if part.get("done"):
                break


def embed(texts: list[str], model: str) -> list[list[float]]:
    data = _post("/api/embed", {"model": model, "input": texts}).json()
    return [list(v) for v in data.get("embeddings") or []]


def status() -> dict:
    """Which configured models the local server has pulled (for the readiness check)."""
    settings = get_settings()
    try:
        tags = requests.get(_url("/api/tags"), timeout=3).json().get("models") or []
    except (requests.RequestException, ValueError):
        return {"reachable": False, "models": []}
    names = {t.get("name", "") for t in tags} | {t.get("name", "").split(":")[0] for t in tags}
    return {"reachable": True,
            "models": {m: m in names or f"{m}:latest" in names
                       for m in (settings.ollama_model, settings.ollama_embed_model)}}
