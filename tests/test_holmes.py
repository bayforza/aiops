"""HolmesGPT as deep investigation: local model first, Claude only when allowed and still uncertain."""

from __future__ import annotations

import asyncio
import json

import httpx
import respx

from aiops_copilot.collectors import FixtureCollector
from aiops_copilot.config import HolmesGPTConfig, Settings
from aiops_copilot.factory import build_escalation
from aiops_copilot.models import Alert, IncidentContext
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.providers.holmes import HolmesGPTInvestigator
from eval.run_eval import load_fixtures

URL = "http://holmes.test"
GOOD = {"category": "config_error", "root_cause": "rules.yaml line 12 is invalid YAML (from ConfigMap fraud-rules).",
        "confidence": 0.85, "evidence": ["yaml: line 12", "ConfigMap fraud-rules changed 09:52"],
        "runbook_id": "config-error"}


def case(name: str) -> dict:
    return next(c for c in load_fixtures() if c["name"] == name)


def run(settings, runbooks, engines, labels=None):
    c = case("config-yaml-parse-error")
    ctx = IncidentContext.model_validate(c["context"])
    alert = Alert.model_validate(c["alert"])
    alert.labels.update(labels or {})
    return asyncio.run(Pipeline(settings, [FixtureCollector(ctx, c["workload"])], runbooks,
                                escalation=engines).run(alert))


@respx.mock
def test_holmes_request_and_answer(settings, runbooks, monkeypatch):
    monkeypatch.setenv("AIOPS_HOLMES_API_KEY", "k")
    route = respx.post(f"{URL}/api/chat").mock(return_value=httpx.Response(200, json={
        "analysis": json.dumps(GOOD), "conversation_history": [], "tool_calls": [{"tool_name": "kubectl_describe"}],
        "metadata": {"usage": {"prompt_tokens": 9000, "completion_tokens": 400}}}))
    holmes = HolmesGPTInvestigator(HolmesGPTConfig(url=URL), model="local")
    inc = run(settings, runbooks, [holmes])
    body = json.loads(route.calls[0].request.content)
    assert route.calls[0].request.headers["X-API-Key"] == "k"
    assert body["model"] == "local" and body["response_format"]["type"] == "json_schema"
    assert "Do not change anything" in body["ask"] and "fraud-scorer" in body["ask"]
    assert inc.analysis.answered_by["name"] == "holmesgpt/local"
    assert inc.analysis.category.value == "config_error" and inc.analysis.deep_investigation["used"]


@respx.mock
def test_claude_through_holmes_only_when_cloud_is_allowed(settings, runbooks):
    weak = {**GOOD, "confidence": 0.3}

    def answer(request):
        model = json.loads(request.content)["model"]
        return httpx.Response(200, json={"analysis": json.dumps(weak if model == "local" else GOOD)})

    route = respx.post(f"{URL}/api/chat").mock(side_effect=answer)
    cfg = HolmesGPTConfig(url=URL, model="local", cloud_model="claude")
    settings.investigation.holmesgpt = cfg
    settings.investigation.escalation = "holmesgpt"
    engines = build_escalation(settings)
    assert [(e.model, e.kind) for e in engines] == [("local", "local"), ("claude", "cloud")]

    run(settings, runbooks, engines)  # cloud.enabled is false: Claude is never asked
    assert [json.loads(c.request.content)["model"] for c in route.calls] == ["local"]

    def models_since(n):
        return [json.loads(c.request.content)["model"] for c in list(route.calls)[n:]]

    settings.cloud.enabled = True
    n = len(route.calls)
    run(settings, runbooks, engines, labels={"data_classification": "restricted"})
    assert models_since(n) == ["local"]  # data stays local

    n = len(route.calls)
    inc = run(settings, runbooks, engines)
    assert models_since(n) == ["local", "claude"]
    # Claude's answer is held to the same evidence score as every other engine's.
    assert inc.analysis.deep_investigation["name"] == "holmesgpt/claude"
    assert inc.analysis.confidence <= inc.analysis.evidence_score


def test_holmes_is_configurable():
    s = Settings.model_validate({"investigation": {"escalation": "holmesgpt",
                                                   "holmesgpt": {"url": URL, "cloud_model": "claude"}}})
    assert s.investigation.holmesgpt.model == "local" and s.investigation.holmesgpt.cloud_model == "claude"
