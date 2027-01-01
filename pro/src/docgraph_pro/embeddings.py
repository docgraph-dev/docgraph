# SPDX-License-Identifier: AGPL-3.0-or-later
"""Embeddings: OpenAI-compatible endpoint first, local ONNX (fastembed) fallback.

Speed rules:
- identical text is embedded once ever (cache keyed by sha256(text) + model)
- texts are embedded in batches, never one round-trip per fact
- the provider choice is sticky per process after the first successful probe
"""

import hashlib
import json
import os
from typing import Protocol

from . import cost
from .config import Settings


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Embedder(Protocol):
    model: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class EndpointEmbedder:
    """Uses the same DOCGRAPH_BASE_URL / DOCGRAPH_API_KEY config as core
    extraction, or an explicit llm_config=(base_url, api_key, model_id) from
    the admin console's embedding selection."""

    def __init__(self, settings: Settings, llm_config=None):
        from openai import OpenAI

        if llm_config is not None:
            base_url, api_key, model = llm_config
        else:
            base_url = os.getenv("DOCGRAPH_BASE_URL", "http://localhost:11434/v1")
            api_key = os.getenv("DOCGRAPH_API_KEY", "ollama")
            model = settings.embed_model
        self.model = model
        self.dim = 0  # probed on first embed
        self._client = OpenAI(base_url=base_url, api_key=api_key)

    def embed(self, texts: list[str]) -> list[list[float]]:
        r = self._client.embeddings.create(model=self.model, input=texts)
        cost.record(self.model, getattr(r, "usage", None))
        vecs = [d.embedding for d in r.data]
        if vecs:
            self.dim = len(vecs[0])
        return vecs


class LocalEmbedder:
    """In-process CPU embeddings; no server, works offline."""

    def __init__(self, settings: Settings):
        from fastembed import TextEmbedding

        self.model = settings.local_model
        self._engine = TextEmbedding(model_name=self.model)
        self.dim = len(next(self._engine.embed(["dimension probe"])))

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._engine.embed(texts)]


class AutoEmbedder:
    """Endpoint first; on any failure fall back to local and stay there."""

    def __init__(self, settings: Settings):
        self._settings = settings
        self._primary = EndpointEmbedder(settings)
        self._fallback: LocalEmbedder | None = None
        self._use_local = False
        self.model = self._primary.model
        self.dim = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not self._use_local:
            try:
                vecs = self._primary.embed(texts)
                self.dim = self._primary.dim
                return vecs
            except Exception:
                self._use_local = True
        if self._fallback is None:
            self._fallback = LocalEmbedder(self._settings)
        self.model = self._fallback.model
        self.dim = self._fallback.dim
        return self._fallback.embed(texts)


_EMB_CACHE: dict = {}


def get_embedder(settings: Settings, conn=None) -> Embedder:
    """Resolve the embedder from live config when a connection is given (an
    admin-selected embedding model wins over the provider setting); cached
    per process so the heavy local model loads once."""
    llm_config = None
    if conn is not None:
        from . import runtime_config

        cfg = runtime_config.get_config(conn)
        if cfg.get("model.embedding") is not None:
            llm_config = runtime_config.resolve_llm(conn, settings, "embedding")
    if llm_config is not None:
        key = ("endpoint", llm_config)
        if key not in _EMB_CACHE:
            _EMB_CACHE[key] = EndpointEmbedder(settings, llm_config=llm_config)
        return _EMB_CACHE[key]
    key = (settings.embed_provider, settings.embed_model, settings.local_model)
    if key not in _EMB_CACHE:
        if settings.embed_provider == "endpoint":
            _EMB_CACHE[key] = EndpointEmbedder(settings)
        elif settings.embed_provider == "local":
            _EMB_CACHE[key] = LocalEmbedder(settings)
        else:
            _EMB_CACHE[key] = AutoEmbedder(settings)
    return _EMB_CACHE[key]


def probe_dim(settings: Settings, embedder: Embedder | None = None) -> int:
    emb = embedder or get_embedder(settings)
    if getattr(emb, "dim", 0):
        return emb.dim
    vecs = emb.embed(["dimension probe"])
    return len(vecs[0])


def embed_cached(
    conn,
    embedder: Embedder,
    texts: list[str],
    batch: int = 64,
) -> dict[str, list[float]]:
    """Return {text_sha: vector} for every text, embedding only cache misses."""
    unique = {text_sha(t): t for t in texts}
    if not unique:
        return {}
    shas = list(unique)
    found: dict[str, list[float]] = {}
    rows = conn.execute(
        "SELECT text_sha, vec FROM pro_embeddings WHERE model = %s AND text_sha = ANY(%s)",
        (embedder.model, shas),
    ).fetchall()
    for sha, vec in rows:
        found[sha] = json.loads(vec) if isinstance(vec, str) else list(vec)
    missing = [s for s in shas if s not in found]
    for i in range(0, len(missing), batch):
        part = missing[i : i + batch]
        vecs = embedder.embed([unique[s] for s in part])
        conn.executemany(
            "INSERT INTO pro_embeddings(text_sha, model, dim, vec) VALUES (%s,%s,%s,%s) "
            "ON CONFLICT (text_sha, model) DO NOTHING",
            [(s, embedder.model, len(v), json.dumps(v)) for s, v in zip(part, vecs)],
        )
        found.update(zip(part, vecs))
    return found
