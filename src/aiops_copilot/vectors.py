"""Embeddings and vector search for similar-incident retrieval (RAG).

Two embedders:
- ``HashingEmbedder``: feature hashing of words and word pairs. No model, no network, deterministic,
  good enough to find the same failure on the same kind of workload. The default.
- ``OpenAIEmbedder``: any OpenAI-compatible ``/v1/embeddings`` endpoint, e.g. Ollama with ``bge-m3`` or
  ``nomic-embed-text``, llama.cpp server or vLLM. Better at "same meaning, different words".

Two indexes:
- ``SqliteIndex``: vectors stored next to the incidents, brute-force cosine. Fine for tens of thousands
  of entries in one pod.
- ``PgVectorIndex``: PostgreSQL with the pgvector extension, for several replicas and large histories.
  Needs ``pip install 'aiops-copilot[pgvector]'``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Protocol

import httpx

from .config import EmbeddingConfig

_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_.\-/]{1,40}")
_NOISE = re.compile(r"^[0-9a-f]{6,}$|^[a-z0-9]{5}$")  # hashes and pod suffixes


def _tokens(text: str) -> list[str]:
    out = []
    for t in _TOKEN.findall(text.lower()):
        t = t.strip(".-/_")
        if len(t) >= 2 and not _NOISE.match(t):
            out.append(t)
    return out


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class Embedder(Protocol):
    name: str
    dimensions: int

    async def embed(self, text: str) -> list[float]: ...


class HashingEmbedder:
    name = "hashing"

    def __init__(self, dimensions: int = 384):
        self.dimensions = dimensions

    async def embed(self, text: str) -> list[float]:
        return self.embed_sync(text)

    def embed_sync(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        toks = _tokens(text)
        features = toks + [f"{a} {b}" for a, b in zip(toks, toks[1:], strict=False)]
        for f in features:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            vec[h % self.dimensions] += 1.0 if (h >> 63) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in vec))
        return [round(x / norm, 6) for x in vec] if norm else vec


class OpenAIEmbedder:
    name = "openai"

    def __init__(self, cfg: EmbeddingConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.dimensions = cfg.dimensions
        self.client = client or httpx.AsyncClient(timeout=cfg.timeout_s)

    async def embed(self, text: str) -> list[float]:
        resp = await self.client.post(f"{self.cfg.base_url.rstrip('/')}/embeddings",
                                      headers={"Authorization": f"Bearer {self.cfg.api_key}"},
                                      json={"model": self.cfg.model, "input": text[:8000]})
        resp.raise_for_status()
        vec = resp.json()["data"][0]["embedding"]
        self.dimensions = len(vec)
        return vec


def build_embedder(cfg: EmbeddingConfig) -> Embedder:
    return OpenAIEmbedder(cfg) if cfg.provider == "openai" else HashingEmbedder(cfg.dimensions)


class VectorIndex(Protocol):
    def get(self, signature: str) -> dict[str, Any] | None: ...

    def put(self, signature: str, body: dict[str, Any], embedding: list[float] | None) -> None: ...

    def search(self, embedding: list[float], k: int) -> list[tuple[float, dict[str, Any]]]: ...

    def all(self) -> list[dict[str, Any]]: ...


class SqliteIndex:
    def __init__(self, store: Any):
        self.store = store

    def get(self, signature: str) -> dict[str, Any] | None:
        rows = self.store.knowledge(signature)
        return rows[0] if rows else None

    def put(self, signature: str, body: dict[str, Any], embedding: list[float] | None) -> None:
        body = {k: v for k, v in body.items() if k not in ("signature", "updated_at", "embedding")}
        self.store.save_knowledge(signature, body, embedding)

    def search(self, embedding: list[float], k: int) -> list[tuple[float, dict[str, Any]]]:
        scored = [(cosine(embedding, e["embedding"]), e) for e in self.store.knowledge() if e.get("embedding")]
        scored.sort(key=lambda x: -x[0])
        return scored[:k]

    def all(self) -> list[dict[str, Any]]:
        return self.store.knowledge()


class PgVectorIndex:
    """PostgreSQL + pgvector. The table is created on first use; the extension must be installable."""

    def __init__(self, dsn: str, dimensions: int, table: str = "aiops_knowledge"):
        try:
            import psycopg  # noqa: PLC0415 - optional dependency
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise RuntimeError("knowledge.backend pgvector needs: pip install 'aiops-copilot[pgvector]'") from exc
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
            raise ValueError("invalid table name")
        self.table, self.dimensions = table, dimensions
        self.conn = psycopg.connect(dsn, autocommit=True)
        with self.conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute(f"CREATE TABLE IF NOT EXISTS {table} (signature text PRIMARY KEY, "
                        f"updated_at timestamptz NOT NULL DEFAULT now(), body jsonb NOT NULL, "
                        f"embedding vector({int(dimensions)}))")

    @staticmethod
    def _vec(embedding: list[float]) -> str:
        return "[" + ",".join(f"{x:.6f}" for x in embedding) + "]"

    def _row(self, sig: str, body: Any, emb: Any = None) -> dict[str, Any]:
        body = body if isinstance(body, dict) else json.loads(body)
        return {"signature": sig, **body, "embedding": emb}

    def get(self, signature: str) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT signature, body FROM {self.table} WHERE signature = %s", (signature,))
            row = cur.fetchone()
        return self._row(*row) if row else None

    def put(self, signature: str, body: dict[str, Any], embedding: list[float] | None) -> None:
        body = {k: v for k, v in body.items() if k not in ("signature", "updated_at", "embedding")}
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {self.table} (signature, body, embedding) VALUES (%s, %s, %s::vector) "
                f"ON CONFLICT (signature) DO UPDATE SET body = EXCLUDED.body, embedding = EXCLUDED.embedding, "
                f"updated_at = now()",
                (signature, json.dumps(body), self._vec(embedding) if embedding else None))

    def search(self, embedding: list[float], k: int) -> list[tuple[float, dict[str, Any]]]:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT signature, body, 1 - (embedding <=> %s::vector) AS score FROM {self.table} "
                        f"WHERE embedding IS NOT NULL ORDER BY embedding <=> %s::vector LIMIT %s",
                        (self._vec(embedding), self._vec(embedding), k))
            return [(float(score), self._row(sig, body)) for sig, body, score in cur.fetchall()]

    def all(self) -> list[dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT signature, body FROM {self.table} ORDER BY updated_at DESC")
            return [self._row(sig, body) for sig, body in cur.fetchall()]
