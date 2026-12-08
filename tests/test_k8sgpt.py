from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aiops_copilot.config import K8sGPTConfig, KubernetesConfig, SignalsConfig
from aiops_copilot.factory import build_signal_providers
from aiops_copilot.models import Alert, IncidentContext, Target
from aiops_copilot.providers.k8sgpt import K8sGPTSignalProvider, classify, to_signals

RECORDED = json.loads((Path(__file__).parent / "fixtures" / "k8sgpt-demo.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)


def test_known_texts_map_to_our_signal_kinds():
    assert classify('Back-off pulling image "nginx:1.27-alpne"')[0] == "image_pull"
    assert classify("the last termination reason is OOMKilled container=app")[0] == "oom_killed"
    assert classify('configmap "notification-config" not found')[0] == "config_error"
    assert classify("back-off 5m0s restarting failed container=app")[0] == "crash_loop"
    assert classify("Service has not ready endpoints") is None


def test_only_results_about_the_target_are_used():
    sig = to_signals(RECORDED, Target(namespace="demo", workload="payment-gateway"))
    kinds = {s.kind: s for s in sig}
    assert set(kinds) == {"crash_loop", "k8sgpt_finding"}  # not inventory-svc's image pull, not the node
    assert all(s.source == "k8sgpt" for s in sig)
    assert "not ready endpoints" in kinds["k8sgpt_finding"].detail


def test_node_results_need_the_alert_host():
    sig = to_signals(RECORDED, Target(host="aiops-worker"))
    assert [s.kind for s in sig] == ["disk_full"]


def test_command_is_read_only_and_scoped():
    p = K8sGPTSignalProvider(K8sGPTConfig(filters=["Pod"]), KubernetesConfig(context="kind-aiops"))
    cmd = p.command("demo")
    assert cmd[:4] == ["k8sgpt", "analyze", "--output", "json"]
    assert "--explain" not in cmd
    assert cmd[cmd.index("--namespace") + 1] == "demo"
    assert cmd[cmd.index("--kubecontext") + 1] == "kind-aiops"
    assert "--kubecontext" not in K8sGPTSignalProvider(K8sGPTConfig(), KubernetesConfig(
        in_cluster=True, context="x")).command("demo")


def test_provider_runs_k8sgpt_and_parses():
    seen = {}

    async def runner(cmd, timeout):
        seen["cmd"] = cmd
        return json.dumps(RECORDED)

    p = K8sGPTSignalProvider(K8sGPTConfig(), runner=runner)
    sig = asyncio.run(p.signals(Alert(), Target(namespace="demo", workload="inventory-svc"), IncidentContext(), NOW))
    assert [s.kind for s in sig] == ["image_pull"]
    assert seen["cmd"][seen["cmd"].index("--namespace") + 1] == "demo"


def test_failing_k8sgpt_is_recorded_not_fatal(settings, runbooks):
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.providers import RuleSignalProvider

    async def broken(cmd, timeout):
        raise FileNotFoundError("k8sgpt")

    pipe = Pipeline(settings, [], runbooks, signal_providers=[
        RuleSignalProvider(), K8sGPTSignalProvider(K8sGPTConfig(), runner=broken)])
    inc = asyncio.run(pipe.run(Alert.model_validate(
        {"labels": {"alertname": "KubePodCrashLooping", "namespace": "demo", "pod": "x-1"}})))
    assert any(e.startswith("signals/k8sgpt:") for e in inc.context.errors)


def test_config_accepts_k8sgpt(settings):
    s = settings.model_copy(update={"signals": SignalsConfig(providers=["rules", "k8sgpt"])})
    assert [p.name for p in build_signal_providers(s)] == ["rules", "k8sgpt"]
    with pytest.raises(ValueError):
        SignalsConfig(providers=["nope"])
