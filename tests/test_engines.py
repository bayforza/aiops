"""Pluggable engines: signal providers, JSON schema output and deep investigation (escalation)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from aiops_copilot.collectors import FixtureCollector
from aiops_copilot.config import Settings
from aiops_copilot.llm import LLMClient, answer_schema
from aiops_copilot.models import Alert, IncidentContext, Signal
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.providers import RuleSignalProvider, merge_signals
from eval.run_eval import load_fixtures, summarize


def case(name: str) -> dict:
    return next(c for c in load_fixtures() if c["name"] == name)


class FakeInvestigator:
    def __init__(self, answer: dict | None = None, error: Exception | None = None, kind: str = "local"):
        self.name, self.model, self.kind = "holmesgpt", "fake-model", kind
        self.answer, self.error, self.calls = answer, error, 0

    async def investigate(self, req):
        self.calls += 1
        assert req.context_text  # the engine gets our compact summary as a starting point
        if self.error:
            raise self.error
        return self.answer, {"prompt_tokens": 5000, "completion_tokens": 300}


class FakeSignals:
    def __init__(self, name: str, signals: list[Signal] | None = None, error: Exception | None = None):
        self.name, self._signals, self.error = name, signals or [], error

    async def signals(self, alert, target, ctx, reference):
        if self.error:
            raise self.error
        return self._signals


def run(settings, runbooks, c: dict, alert_labels: dict | None = None, **kw):
    ctx = IncidentContext.model_validate(c.get("context") or {})
    alert = Alert.model_validate(c["alert"])
    alert.labels.update(alert_labels or {})
    return asyncio.run(Pipeline(settings, [FixtureCollector(ctx, c.get("workload"))], runbooks, **kw).run(alert))


CONFIG = {"category": "config_error", "root_cause": "YAML syntax error in rules.yaml", "confidence": 0.9,
          "evidence": ["yaml: line 12"], "runbook_id": None}


def test_escalation_used_when_still_uncertain(settings, runbooks):
    deep = FakeInvestigator(CONFIG)
    inc = run(settings, runbooks, case("config-yaml-parse-error"), escalation=deep)
    a = inc.analysis
    assert deep.calls == 1
    assert a.category.value == "config_error" and a.source == "holmesgpt"
    assert a.answered_by == {"name": "holmesgpt", "model": "fake-model", "kind": "local"}
    assert a.confidence == min(0.7, a.evidence_score)  # never above what the evidence supports
    assert a.deep_investigation["used"] is True
    assert inc.model_calls[-1].name == "holmesgpt" and inc.model_calls[-1].prompt_tokens == 5000


def test_no_escalation_when_strong_rule_decides(settings, runbooks):
    deep = FakeInvestigator(CONFIG)
    inc = run(settings, runbooks, case("oom-checkout-cache"), escalation=deep)
    assert deep.calls == 0
    assert inc.analysis.category.value == "oom" and inc.analysis.deep_investigation is None


def test_cloud_engine_never_sees_local_only_data(settings, runbooks):
    settings.cloud.local_only_namespaces = ["config"]  # even with cloud.enabled false
    deep = FakeInvestigator(CONFIG, kind="cloud")
    c = case("config-yaml-parse-error")
    inc = run(settings, runbooks, c, alert_labels={"namespace": "config"}, escalation=deep)
    assert deep.calls == 0
    assert any("skipped" in n for n in inc.analysis.notes)


def test_cloud_engine_blocked_by_classification_label(settings, runbooks):
    deep = FakeInvestigator(CONFIG, kind="cloud")
    run(settings, runbooks, case("config-yaml-parse-error"),
        alert_labels={"data_classification": "restricted"}, escalation=deep)
    assert deep.calls == 0


def test_failed_escalation_keeps_previous_result(settings, runbooks):
    deep = FakeInvestigator(error=RuntimeError("timeout"))
    inc = run(settings, runbooks, case("config-yaml-parse-error"), escalation=deep)
    assert inc.analysis.answered_by["kind"] == "rules"
    assert any("failed" in n for n in inc.analysis.notes)
    assert inc.model_calls[-1].ok is False


def test_unsupported_escalation_answer_is_not_used(settings, runbooks):
    # The engine picks a category no signal supports, with low confidence: the rules result is kept.
    deep = FakeInvestigator(dict(CONFIG, category="unknown", confidence=0.1))
    inc = run(settings, runbooks, case("config-yaml-parse-error"), escalation=deep)
    assert deep.calls == 1
    assert inc.analysis.deep_investigation["used"] is False
    assert inc.analysis.answered_by["kind"] == "rules"


def test_signal_providers_merge_and_fail_soft(settings, runbooks):
    extra = FakeSignals("k8sgpt", [Signal(kind="oom_killed", detail="k8sgpt: OOMKilled", weight=0.4, source="k8sgpt"),
                                   Signal(kind="k8sgpt_finding", detail="x", weight=0.3, source="k8sgpt")])
    broken = FakeSignals("broken", error=RuntimeError("binary missing"))
    rules = RuleSignalProvider(settings.context.window_minutes)
    inc = run(settings, runbooks, case("oom-checkout-cache"), signal_providers=[rules, extra, broken])
    by_kind = {s.kind: s for s in inc.signals}
    assert by_kind["oom_killed"].source == "rules"  # the stronger one wins
    assert by_kind["k8sgpt_finding"].source == "k8sgpt"
    assert any(e.startswith("signals/broken") for e in inc.context.errors)
    assert inc.analysis.category.value == "oom"


def test_merge_signals_orders_by_weight():
    out = merge_signals([[Signal(kind="a", detail="", weight=0.2)],
                         [Signal(kind="b", detail="", weight=0.9), Signal(kind="a", detail="", weight=0.5)]])
    assert [(s.kind, s.weight) for s in out] == [("b", 0.9), ("a", 0.5)]


def test_answer_schema_limits_runbooks(runbooks):
    schema = answer_schema([runbooks.get("oom-increase-memory")])
    assert schema["properties"]["runbook_id"]["anyOf"][0]["enum"] == ["oom-increase-memory"]
    assert answer_schema([])["properties"]["runbook_id"] == {"type": "null"}


@respx.mock
def test_json_object_fallback_mode():
    route = respx.post("http://llm.test/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": '{"category": "oom"}'}}]}))
    client = LLMClient("http://llm.test/v1", "m", structured_output="json_object")
    answer, _ = asyncio.run(client.complete_json([{"role": "user", "content": "x"}], schema={"type": "object"}))
    assert answer["category"] == "oom"
    assert json.loads(route.calls[0].request.content)["response_format"] == {"type": "json_object"}


def test_unknown_engines_are_rejected():
    with pytest.raises(ValueError):
        Settings.model_validate({"signals": {"providers": ["rules", "nope"]}})
    with pytest.raises(ValueError):
        Settings.model_validate({"investigation": {"escalation": "k9s-magic"}})
    assert Settings.model_validate({"investigation": {"escalation": "holmesgpt"}}).investigation.escalation


def test_eval_summary_counts_contribution_and_harm():
    base = {"runbook_ok": True, "seconds": 1.0, "evidence_score": 0.5, "route": "local", "cloud_called": False,
            "cloud_agreed": None, "escalated": False}
    rows = [
        dict(base, name="a", expected="oom", got="oom", ok=True, rules_ok=False, contribution=True, harm=False),
        dict(base, name="b", expected="oom", got="dependency", ok=False, rules_ok=True, contribution=False,
             harm=True),
    ]
    s = summarize(rows, "m", "h")
    assert s["contribution"] == 1 and s["harm"] == 1 and s["harm_cases"] == ["b"]
    assert s["confusion"] == {"oom": {"oom": 1, "dependency": 1}}
