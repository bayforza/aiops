"""Learned resolutions, RAG examples and post-action verification: the copilot asks models less over time."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import respx
from fastapi.testclient import TestClient

from aiops_copilot.audit import AuditLog
from aiops_copilot.collectors import FixtureCollector
from aiops_copilot.config import CorrelationConfig, KnowledgeConfig, VerificationConfig
from aiops_copilot.correlate import Correlator
from aiops_copilot.knowledge import KnowledgeBase, signature
from aiops_copilot.llm import LLMClient
from aiops_copilot.models import Alert, Category, IncidentContext, utcnow
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app
from aiops_copilot.store import Store
from aiops_copilot.training import export_dataset
from aiops_copilot.vectors import HashingEmbedder, SqliteIndex, cosine
from aiops_copilot.verify import Verifier
from eval.run_eval import load_fixtures

URL = "http://llm.test/v1"
ANSWER = {"category": "config_error", "confidence": 0.8, "root_cause": "rules.yaml has a YAML syntax error.",
          "evidence": ["yaml: line 12"], "runbook_id": "config-error"}


def case(name: str) -> dict:
    return next(c for c in load_fixtures() if c["name"] == name)


def reply(obj: dict) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(obj)}}],
                                     "usage": {"prompt_tokens": 700, "completion_tokens": 60}})


class World:
    def __init__(self, settings, runbooks, tmp_path, **kcfg):
        self.store = Store(tmp_path / "aiops.db")
        self.kb = KnowledgeBase(KnowledgeConfig(**kcfg), SqliteIndex(self.store))
        self.settings, self.runbooks = settings, runbooks
        self.correlator = Correlator(CorrelationConfig(), self.store)
        self.verifier = Verifier(VerificationConfig(window_hours=24, detect_merged_prs=False), self.store,
                                 self.correlator, self.kb, AuditLog(settings.audit_path))

    def run(self, c: dict, labels: dict | None = None):
        ctx = IncidentContext.model_validate(c.get("context") or {})
        alert = Alert.model_validate(c["alert"])
        alert.labels.update(labels or {})
        pipe = Pipeline(self.settings, [FixtureCollector(ctx, (labels or {}).get("workload", c.get("workload")))],
                        self.runbooks, llms=[LLMClient(URL, "qwen", name="qwen")], knowledge=self.kb,
                        audit=AuditLog(self.settings.audit_path))
        inc = asyncio.run(pipe.run(alert))
        d = self.correlator.assign(alert)
        inc.group_id = d.group.id
        self.correlator.link_incident(d.group.id, inc.id)
        self.store.save_incident(inc)
        return inc

    def fix_worked(self, inc):
        self.verifier.start(inc, by="ops")
        self.store.set_status(inc.id, "resolved")
        done = asyncio.run(self.verifier.check_once(utcnow() + timedelta(hours=25)))
        return self.store.get_incident(inc.id) if done else None


@respx.mock
def test_verified_fix_is_answered_from_memory_without_a_model(settings, runbooks, tmp_path):
    route = respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path)
    c = case("config-yaml-parse-error")
    for _ in range(2):
        inc = w.run(c)
        assert inc.analysis.answered_by["kind"] == "local"
        verified = w.fix_worked(inc)
        assert verified.verification["status"] == "worked"
    assert verified.verification["learned"]["trusted"] is True
    calls = route.call_count
    third = w.run(c)
    assert route.call_count == calls  # no model was asked
    assert third.analysis.answered_by["kind"] == "memory" and third.analysis.source == "memory"
    assert third.analysis.category == Category.CONFIG_ERROR and third.analysis.runbook_id == "config-error"
    assert third.analysis.memory["worked"] == 2 and "memory" in third.timings_ms


@respx.mock
def test_recurrence_fails_verification_and_memory_stops_being_trusted(settings, runbooks, tmp_path):
    respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path)
    c = case("config-yaml-parse-error")
    for _ in range(2):
        w.fix_worked(w.run(c))
    inc = w.run(c)  # from memory
    w.verifier.start(inc, by="ops")
    # The same problem comes back after the fix: a new group with the same key.
    later = utcnow() + timedelta(hours=2)
    w.correlator.assign(Alert.model_validate(c["alert"]), later)
    asyncio.run(w.verifier.check_once(later + timedelta(minutes=5)))
    assert w.store.get_incident(inc.id).verification["status"] == "failed"
    entry = w.kb.index.get(inc.signature)
    assert w.kb.successes(entry) == (2, 1) and not w.kb.trusted(entry)  # 67% < 80%
    assert w.run(c).analysis.answered_by["kind"] == "local"  # back to the model


def test_trust_needs_enough_successes_at_a_good_rate():
    kb = KnowledgeBase(KnowledgeConfig(min_verified=2, min_success_rate=0.8), index=None)
    assert not kb.trusted({"worked": 1})
    assert kb.trusted({"worked": 2})
    assert not kb.trusted({"worked": 2, "failed": 1})
    assert kb.trusted({"worked": 4, "failed": 1})
    assert kb.trusted({"worked": 1, "confirmed": 1})


@respx.mock
def test_alert_still_firing_at_window_end_fails(settings, runbooks, tmp_path):
    respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path)
    inc = w.run(case("config-yaml-parse-error"))
    w.verifier.start(inc, by="ops")
    asyncio.run(w.verifier.check_once(utcnow() + timedelta(hours=1)))
    assert w.store.get_incident(inc.id).verification["status"] == "watching"
    asyncio.run(w.verifier.check_once(utcnow() + timedelta(hours=25)))
    v = w.store.get_incident(inc.id).verification
    assert v["status"] == "failed" and "still firing" in v["reason"]


@respx.mock
def test_similar_verified_incidents_are_given_to_the_model(settings, runbooks, tmp_path):
    route = respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path, min_similarity=0.3)
    c = case("config-yaml-parse-error")
    w.fix_worked(w.run(c))
    other = w.run(c, {"pod": "pricing-6c9d7b8f5e-a1s2d", "workload": "pricing", "namespace": "shop"})
    assert other.analysis.answered_by["kind"] == "local"  # different signature: not reused
    assert other.analysis.similar and other.analysis.similar[0]["category"] == "config_error"
    prompt = json.loads(route.calls[-1].request.content)["messages"][-1]["content"]
    assert "Similar past incidents" in prompt


def test_memory_never_contradicts_a_strong_rule(settings, runbooks, tmp_path):
    w = World(settings, runbooks, tmp_path)
    c = case("oom-checkout-cache")
    inc = w.run(c)
    sig = signature(inc)
    w.kb.index.put(sig, {"category": "dependency", "root_cause": "wrong", "worked": 5}, None)
    again = w.run(c)
    assert again.analysis.category == Category.OOM and again.analysis.source != "memory"


def test_hashing_embedder_finds_the_same_failure():
    e = HashingEmbedder(256)
    a = e.embed_sync("alert KubePodCrashLooping log ERROR yaml: line 12: mapping values are not allowed")
    b = e.embed_sync("alert KubePodCrashLooping log ERROR yaml: line 40: mapping values are not allowed")
    c = e.embed_sync("alert NodeDown finding vmware host_disconnected ESXi host esx03 NOT_RESPONDING")
    assert cosine(a, b) > 0.8 > cosine(a, c)


@respx.mock
def test_operator_rating_teaches_and_fix_applied_starts_verification(settings, runbooks, tmp_path):
    respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path)
    inc = w.run(case("config-yaml-parse-error"))
    pipe = Pipeline(settings, [], runbooks, knowledge=w.kb, audit=AuditLog(settings.audit_path))
    client = TestClient(create_app(pipe, store=w.store, correlator=w.correlator, verifier=w.verifier))
    assert client.post(f"/api/incidents/{inc.id}/feedback", json={"root_cause": "correct"}).status_code == 201
    assert w.kb.index.get(inc.signature)["confirmed"] == 1
    r = client.post(f"/api/incidents/{inc.id}/applied", json={"note": "fixed the YAML"}).json()
    assert r["verification"]["status"] == "watching"
    assert client.get("/api/knowledge").json()[0]["successes"] == 1


@respx.mock
def test_verified_incidents_become_training_examples(settings, runbooks, tmp_path):
    respx.post(f"{URL}/chat/completions").mock(return_value=reply(ANSWER))
    w = World(settings, runbooks, tmp_path)
    w.fix_worked(w.run(case("config-yaml-parse-error")))
    rep = export_dataset(w.store, runbooks, tmp_path / "train")
    assert rep.written == 1
    manifest = json.loads((tmp_path / "train" / "manifest.jsonl").read_text(encoding="utf-8"))
    assert manifest["label"] == "verified"
