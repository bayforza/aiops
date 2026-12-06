"""Learned resolutions: answer known problems from memory, without asking any model.

The copilot's goal is to need the cloud less and the local model less as it sees more incidents:

    alert -> signals -> memory hit?  yes -> root cause + fix from a verified past incident (milliseconds)
                                     no  -> similar verified incidents as examples -> local model -> ...
    fix applied -> 24 h verification (verify.py) -> worked / failed -> memory updated

An incident is known by its **signature**: alert name, target, signal kinds, finding kinds and the
normalised error log templates. These are all known before any model runs. A signature is reused only
after it was verified ``min_verified`` times (fix applied, problem gone for the whole window, or an
operator confirmed the root cause) at ``min_success_rate`` or better. A failed verification counts
against it, so a fix that stops working falls back to the models by itself.

Near matches (cosine similarity over embeddings, see vectors.py) are given to the local model as
examples (RAG). A near match above ``reuse_similarity`` that is itself trusted is reused like an exact one.

A strong rule always wins: memory never contradicts a definitive signal such as OOMKilled.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

from .config import KnowledgeConfig
from .models import Category, Incident, RCAResult
from .vectors import Embedder, HashingEmbedder, PgVectorIndex, SqliteIndex, VectorIndex, build_embedder

log = logging.getLogger("aiops.knowledge")

OUTCOMES = {"worked", "failed", "confirmed", "rejected"}
_VOLATILE = re.compile(r"\b\d+(\.\d+)?(ms|s|m|h|mi|gi|ki|%)?\b|0x[0-9a-f]+|[0-9a-f]{8,}", re.I)


def _norm(text: str) -> str:
    return _VOLATILE.sub("#", text.lower()).strip()[:200]


def target_key(incident: Incident) -> str:
    t = incident.target
    return "/".join(x for x in (t.namespace, t.workload or t.vm or t.host or t.service or t.database) if x) or "-"


def signature(incident: Incident) -> str:
    """Everything here is known before a model runs; names of pods and numbers are left out."""
    ctx = incident.context
    parts = [
        incident.alert.name,
        target_key(incident),
        ",".join(sorted({s.kind for s in incident.signals})),
        ",".join(sorted({f.kind for f in ctx.findings})),
        ",".join(sorted({_norm(t.template) for t in ctx.log_templates if t.is_error})[:3]),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:24]


def describe(incident: Incident) -> str:
    """The text that is embedded for similarity search: what the problem looks like, not who it hit."""
    ctx = incident.context
    lines = [f"alert {incident.alert.name}", incident.alert.annotations.get("summary", "")]
    lines += [f"signal {s.kind}: {s.detail}" for s in incident.signals[:8]]
    lines += [f"finding {f.source} {f.kind}: {f.detail}" for f in ctx.findings[:8]]
    lines += [f"log {t.template}" for t in ctx.log_templates if t.is_error][:5]
    lines += [f"trace {t.service} {t.operation} errors={t.error_spans} downstream={t.downstream}"
              for t in ctx.traces[:5]]
    return "\n".join(x for x in lines if x)


@dataclass
class Lookup:
    hit: dict[str, Any] | None = None  # a trusted entry to reuse, or None
    similarity: float = 0.0
    similar: list[dict[str, Any]] = field(default_factory=list)  # examples for the model


class KnowledgeBase:
    def __init__(self, cfg: KnowledgeConfig, index: VectorIndex, embedder: Embedder | None = None):
        self.cfg = cfg
        self.index = index
        self.embedder = embedder or HashingEmbedder(cfg.embedding.dimensions)

    @classmethod
    def build(cls, cfg: KnowledgeConfig, store: Any) -> KnowledgeBase:
        embedder = build_embedder(cfg.embedding)
        if cfg.backend == "pgvector":
            dsn = os.environ.get(cfg.postgres_dsn_env)
            if not dsn:
                raise RuntimeError(f"knowledge.backend pgvector: set {cfg.postgres_dsn_env}")
            index: VectorIndex = PgVectorIndex(dsn, cfg.embedding.dimensions)
        else:
            index = SqliteIndex(store)
        return cls(cfg, index, embedder)

    # scoring ----------------------------------------------------------------------------------
    def successes(self, e: dict[str, Any]) -> tuple[int, int]:
        ok = int(e.get("worked", 0)) + (int(e.get("confirmed", 0)) if self.cfg.learn_from_ratings else 0)
        bad = int(e.get("failed", 0)) + (int(e.get("rejected", 0)) if self.cfg.learn_from_ratings else 0)
        return ok, bad

    def trusted(self, e: dict[str, Any]) -> bool:
        ok, bad = self.successes(e)
        return ok >= self.cfg.min_verified and ok / max(1, ok + bad) >= self.cfg.min_success_rate

    async def _embed(self, text: str) -> list[float] | None:
        try:
            return await self.embedder.embed(text)
        except Exception as exc:  # noqa: BLE001 - search degrades to exact signatures only
            log.warning("embedding failed: %s", exc)
            return None

    # lookup -----------------------------------------------------------------------------------
    async def lookup(self, incident: Incident) -> Lookup:
        if not self.cfg.enabled:
            return Lookup()
        sig = incident.signature or signature(incident)
        exact = self.index.get(sig)
        out = Lookup()
        if exact and self.trusted(exact):
            out.hit, out.similarity = exact, 1.0
        emb = await self._embed(describe(incident))
        if emb:
            for score, e in self.index.search(emb, max(self.cfg.few_shot * 3, 5)):
                if score < self.cfg.min_similarity:
                    continue
                ok, bad = self.successes(e)
                if ok == 0 or ok <= bad:
                    continue  # only examples that are known to be right
                if out.hit is None and score >= self.cfg.reuse_similarity and self.trusted(e):
                    out.hit, out.similarity = e, score
                if len(out.similar) < self.cfg.few_shot and e.get("signature") != sig:
                    out.similar.append({"signature": e.get("signature"), "similarity": round(score, 3),
                                        "category": e.get("category"), "root_cause": e.get("root_cause"),
                                        "runbook_id": e.get("runbook_id"), "alert": e.get("alert"),
                                        "worked": ok, "failed": bad})
        return out

    def result_from(self, hit: dict[str, Any], similarity: float) -> RCAResult:
        ok, bad = self.successes(hit)
        rate = ok / max(1, ok + bad)
        try:
            category = Category(hit.get("category", "unknown"))
        except ValueError:
            category = Category.UNKNOWN
        confidence = round(min(0.95, 0.6 + 0.35 * rate * min(1.0, ok / 5)) * (similarity if similarity < 1 else 1), 2)
        return RCAResult(
            category=category, root_cause=hit.get("root_cause", ""), confidence=confidence,
            evidence=list(hit.get("evidence", []))[:4], runbook_id=hit.get("runbook_id"), source="memory",
            memory={"signature": hit.get("signature"), "similarity": round(similarity, 3), "worked": ok,
                    "failed": bad, "success_rate": round(rate, 2), "incidents": hit.get("incidents", [])[-5:]},
            answered_by={"name": "memory", "model": "", "kind": "memory"},
            notes=[f"Known problem: the same root cause and fix were verified {ok} time(s) "
                   f"({rate:.0%} success); no model was asked."],
        )

    # learning ---------------------------------------------------------------------------------
    async def learn(self, incident: Incident, outcome: str) -> dict[str, Any] | None:
        """Record an outcome for this incident's signature. Returns the updated entry."""
        if outcome not in OUTCOMES or not self.cfg.enabled:
            return None
        a = incident.analysis
        if a.category == Category.UNKNOWN and outcome in ("worked", "confirmed"):
            return None  # nothing reusable was learned
        sig = incident.signature or signature(incident)
        entry = self.index.get(sig) or {}
        if entry and entry.get("category") != a.category.value and outcome in ("worked", "confirmed"):
            # A different confirmed root cause for the same signature: start over with the new one.
            entry = {}
        entry.update({
            "category": a.category.value, "root_cause": a.root_cause, "runbook_id": a.runbook_id,
            "evidence": a.evidence[:4], "alert": incident.alert.name, "target": target_key(incident),
            "remediation": a.remediation.model_dump(), "text": describe(incident)[:4000],
        } if outcome in ("worked", "confirmed") or not entry else {})
        entry[outcome] = int(entry.get(outcome, 0)) + 1
        entry["last_outcome"] = outcome
        entry["incidents"] = [*[i for i in entry.get("incidents", []) if i != incident.id], incident.id][-20:]
        emb = entry.get("embedding") or await self._embed(entry.get("text") or describe(incident))
        self.index.put(sig, entry, emb)
        entry["signature"] = sig
        return entry

    def entries(self) -> list[dict[str, Any]]:
        out = []
        for e in self.index.all():
            ok, bad = self.successes(e)
            out.append({k: v for k, v in e.items() if k not in ("embedding", "text")} |
                       {"successes": ok, "failures": bad, "trusted": self.trusted(e)})
        return out


def few_shot_text(similar: list[dict[str, Any]]) -> str:
    """Similar verified incidents, as a context section the model reads before answering."""
    if not similar:
        return ""
    lines = ["## Similar past incidents (verified; use them only if the evidence matches)"]
    for s in similar:
        lines.append(f"- similarity {s['similarity']:.2f}, alert {s.get('alert')}: category={s.get('category')}, "
                     f"runbook={s.get('runbook_id')}, fix worked {s.get('worked')}x / failed {s.get('failed')}x. "
                     f"Root cause: {str(s.get('root_cause', ''))[:240]}")
    return "\n".join(lines)
