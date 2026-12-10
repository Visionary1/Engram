from __future__ import annotations

import array
import json
import math
import os
import urllib.error
import urllib.request
from pathlib import Path

from .types import EmbedConfig

GEMINI_MODEL_COLLECTION = "models"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
MAX_EMBED_CHARS = 10000
DEFAULT_BATCH_SIZE = 20


class EmbeddingError(RuntimeError):
    def __init__(self, status: int | None, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def dot_product(a: array.array, b: array.array) -> float:
    if hasattr(math, "sumprod"):
        return float(math.sumprod(a, b))
    return float(sum(x * y for x, y in zip(a, b)))


def resolve_api_key(api_key_file: str | None = None, env_var: str = "GEMINI_API_KEY") -> str | None:
    if api_key_file:
        p = Path(api_key_file).expanduser()
        try:
            if p.is_file():
                val = p.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except (OSError, UnicodeDecodeError) as exc:
            raise EmbeddingError(None, f"Cannot read api_key_file: {getattr(exc, 'strerror', None) or type(exc).__name__}") from None
    env_val = os.environ.get(env_var, "").strip()
    return env_val or None


def normalize_vector(values: list[float]) -> array.array:
    vec = array.array("f", values)
    norm = math.sqrt(dot_product(vec, vec))
    if norm > 0.0:
        inv = 1.0 / norm
        for i in range(len(vec)):
            vec[i] *= inv
    return vec


def _parse_embedding(entry: object, expected_dim: int) -> array.array:
    values = entry.get("values") if isinstance(entry, dict) else None
    if not isinstance(values, list) or not values or (expected_dim > 0 and len(values) != expected_dim):
        raise EmbeddingError(None, "Invalid embedding dimensions in Gemini API response")
    if any(type(value) not in (int, float) for value in values):
        raise EmbeddingError(None, "Invalid embedding value in Gemini API response")
    try:
        vec = normalize_vector(values)
    except (OverflowError, ValueError):
        raise EmbeddingError(None, "Invalid embedding value in Gemini API response") from None
    if not all(map(math.isfinite, vec)):
        raise EmbeddingError(None, "Non-finite embedding in Gemini API response")
    if not any(vec):
        raise EmbeddingError(None, "Zero-norm embedding in Gemini API response")
    return vec


def _sanitize_error(msg: object, api_key: str | None) -> str:
    cleaned = str(msg)
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    return cleaned[:400]


class GeminiEmbedder:
    def __init__(self, config: EmbedConfig) -> None:
        self.config = config

    def api_key(self) -> str | None:
        return resolve_api_key(self.config.api_key_file)

    def embed(self, text: str) -> array.array:
        if not self.config.enabled:
            raise EmbeddingError(None, "Embeddings disabled")
        key = self.api_key()
        if not key:
            raise EmbeddingError(None, "GEMINI_API_KEY not configured")

        model_id = self.config.model.removeprefix(GEMINI_MODEL_COLLECTION + "/")
        url = f"{GEMINI_API_BASE}/{GEMINI_MODEL_COLLECTION}/{model_id}:embedContent"
        body: dict[str, object] = {
            "model": f"{GEMINI_MODEL_COLLECTION}/{model_id}",
            "content": {"parts": [{"text": text[:MAX_EMBED_CHARS]}]},
        }
        if self.config.dim > 0:
            body["output_dimensionality"] = self.config.dim

        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_sec) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_json = json.loads(exc.read().decode("utf-8"))
                detail = err_json.get("error", {}).get("message", "") or str(err_json)
            except Exception:
                detail = str(exc.reason)
            raise EmbeddingError(exc.code, f"HTTP {exc.code}: {_sanitize_error(detail, key)}") from None
        except Exception as exc:
            raise EmbeddingError(None, _sanitize_error(str(exc), key)) from None

        return _parse_embedding(payload.get("embedding") if isinstance(payload, dict) else None, self.config.dim)

    def embed_batch(self, texts: list[str], *, batch_size: int = DEFAULT_BATCH_SIZE) -> list[array.array]:
        if not texts:
            return []
        if len(texts) == 1:
            return [self.embed(texts[0])]
        if not self.config.enabled:
            raise EmbeddingError(None, "Embeddings disabled")
        key = self.api_key()
        if not key:
            raise EmbeddingError(None, "GEMINI_API_KEY not configured")

        model_id = self.config.model.removeprefix(GEMINI_MODEL_COLLECTION + "/")
        url = f"{GEMINI_API_BASE}/{GEMINI_MODEL_COLLECTION}/{model_id}:batchEmbedContents"
        size = max(1, min(100, batch_size))
        results: list[array.array] = []

        for start in range(0, len(texts), size):
            chunk = texts[start : start + size]
            requests_body: list[dict[str, object]] = []
            for text in chunk:
                item: dict[str, object] = {
                    "model": f"{GEMINI_MODEL_COLLECTION}/{model_id}",
                    "content": {"parts": [{"text": text[:MAX_EMBED_CHARS]}]},
                }
                if self.config.dim > 0:
                    item["output_dimensionality"] = self.config.dim
                requests_body.append(item)

            req = urllib.request.Request(
                url,
                data=json.dumps({"requests": requests_body}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=max(self.config.timeout_sec, 30.0)) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    err_json = json.loads(exc.read().decode("utf-8"))
                    detail = err_json.get("error", {}).get("message", "") or str(err_json)
                except Exception:
                    detail = str(exc.reason)
                raise EmbeddingError(exc.code, f"HTTP {exc.code}: {_sanitize_error(detail, key)}") from None
            except Exception as exc:
                raise EmbeddingError(None, _sanitize_error(str(exc), key)) from None

            embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
            if not isinstance(embeddings, list) or len(embeddings) != len(chunk):
                raise EmbeddingError(None, "Unexpected batch embedding count in Gemini API response")
            results.extend(_parse_embedding(emb, self.config.dim) for emb in embeddings)
        return results

    def list_embedding_models(self) -> list[str]:
        if not self.config.enabled:
            raise EmbeddingError(None, "Embeddings disabled")
        key = self.api_key()
        if not key:
            raise EmbeddingError(None, "GEMINI_API_KEY not configured")
        url = f"{GEMINI_API_BASE}/models?pageSize=200"
        req = urllib.request.Request(url, headers={"x-goog-api-key": key}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_sec) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_json = json.loads(exc.read().decode("utf-8"))
                detail = err_json.get("error", {}).get("message", "") or str(err_json)
            except Exception:
                detail = str(exc.reason)
            raise EmbeddingError(exc.code, f"HTTP {exc.code}: {_sanitize_error(detail, key)}") from None
        except Exception as exc:
            raise EmbeddingError(None, _sanitize_error(str(exc), key)) from None

        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            raise EmbeddingError(None, "Invalid model list in Gemini API response")
        out: list[str] = []
        for model in models:
            name = model.get("name") if isinstance(model, dict) else None
            if not isinstance(name, str) or not name.strip():
                raise EmbeddingError(None, "Invalid model name in Gemini API response")
            methods = model.get("supportedGenerationMethods", [])
            if not isinstance(methods, list) or not all(isinstance(method, str) for method in methods):
                raise EmbeddingError(None, "Invalid supported methods in Gemini API response")
            if "embedContent" in methods or "embedding" in name.lower():
                out.append(name.removeprefix(GEMINI_MODEL_COLLECTION + "/"))
        return sorted(out)
