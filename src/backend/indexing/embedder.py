"""Multilingual embedding clients (OpenRouter / OpenAI-compatible API and optional local model)."""

from __future__ import annotations

import math
import time
from typing import Protocol

import httpx

from backend.indexing.config import IndexingConfig

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class Embedder(Protocol):
    @property
    def dim(self) -> int: ...

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        return vec
    return [v / norm for v in vec]


class OpenAICompatibleEmbedder:
    """Calls `/embeddings` on OpenRouter or OpenAI with batching, retries, and dimension checks."""

    def __init__(self, config: IndexingConfig) -> None:
        if not config.embedding_api_key:
            raise ValueError(
                "Missing embedding API key. Set EMBEDDING_API_KEY (or OPENROUTER_API_KEY / OPENAI_API_KEY)."
            )
        self._config = config
        self._endpoint = f"{config.embedding_base_url.rstrip('/')}/embeddings"
        self._headers = {
            "Authorization": f"Bearer {config.embedding_api_key}",
            "Content-Type": "application/json",
        }

    @property
    def dim(self) -> int:
        return self._config.embedding_dim

    def _request_batch(self, batch: list[str]) -> list[list[float]]:
        payload: dict[str, object] = {
            "model": self._config.embedding_model,
            "input": batch,
        }
        # OpenAI / Matryoshka models accept explicit dimensions; skip if model rejects it on retry
        if "text-embedding-3" in self._config.embedding_model:
            payload["dimensions"] = self._config.embedding_dim

        last_exc: Exception | None = None
        for attempt in range(self._config.embedding_max_retries + 1):
            try:
                with httpx.Client(timeout=self._config.embedding_timeout_sec) as client:
                    resp = client.post(self._endpoint, headers=self._headers, json=payload)
                if resp.status_code in _RETRYABLE_STATUS and attempt < self._config.embedding_max_retries:
                    time.sleep(min(2.0 * (attempt + 1), 15.0))
                    continue
                resp.raise_for_status()
                body = resp.json()
                items = sorted(body.get("data") or [], key=lambda x: int(x.get("index", 0)))
                if len(items) != len(batch):
                    raise ValueError(f"Expected {len(batch)} embeddings, got {len(items)}")
                vectors: list[list[float]] = []
                for item in items:
                    vec = [float(x) for x in item["embedding"]]
                    if len(vec) != self._config.embedding_dim:
                        raise ValueError(
                            f"Embedding dim mismatch: model={self._config.embedding_model} returned "
                            f"{len(vec)}, expected EMBEDDING_DIM={self._config.embedding_dim}"
                        )
                    vectors.append(_l2_normalize(vec))
                return vectors
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt < self._config.embedding_max_retries and isinstance(exc, httpx.HTTPError):
                    time.sleep(min(2.0 * (attempt + 1), 15.0))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        bs = max(1, self._config.embedding_batch_size)
        out: list[list[float]] = []
        for i in range(0, len(texts), bs):
            batch = [(t if t and t.strip() else " ") for t in texts[i : i + bs]]
            out.extend(self._request_batch(batch))
        return out

    def embed_query(self, query: str) -> list[float]:
        return self.embed_texts([query])[0]


class LocalSentenceTransformerEmbedder:
    """Optional local multilingual embedder (e.g. `BAAI/bge-m3`) via `sentence-transformers`."""

    def __init__(self, config: IndexingConfig) -> None:
        from sentence_transformers import SentenceTransformer

        self._config = config
        self._model = SentenceTransformer(config.embedding_model)

    @property
    def dim(self) -> int:
        return self._config.embedding_dim

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vecs = self._model.encode(
            texts,
            batch_size=self._config.embedding_batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        out: list[list[float]] = []
        for v in vecs:
            row = [float(x) for x in v.tolist()]
            if len(row) != self._config.embedding_dim:
                raise ValueError(
                    f"Local embedding dim mismatch: got {len(row)}, expected EMBEDDING_DIM={self._config.embedding_dim}"
                )
            out.append(row)
        return out

    def embed_query(self, query: str) -> list[float]:
        return self.embed_texts([query])[0]


def create_embedder(config: IndexingConfig) -> Embedder:
    """Instantiate the configured embedding backend."""
    if config.embedding_provider == "local":
        return LocalSentenceTransformerEmbedder(config)
    return OpenAICompatibleEmbedder(config)
