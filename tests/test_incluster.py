"""In-cluster deployment: config, credentials loading, Prometheus label filter, manifests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import respx
import yaml

from aiops_copilot.collectors import kubernetes as kcollector
from aiops_copilot.collectors.base import Window
from aiops_copilot.collectors.prometheus import QUERIES, PrometheusCollector, with_labels
from aiops_copilot.config import Settings, load_settings
from aiops_copilot.models import Alert, IncidentContext, Target

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "incluster"


def test_incluster_config_loads_as_live():
    s = load_settings(DEPLOY / "config.example.yaml")
    assert s.environment.kind == "live"
    assert s.kubernetes.in_cluster and s.kubernetes.context is None
    assert s.gitops.dry_run and not s.cloud.enabled
    assert s.prometheus.labels == {"cluster": "dc01-ops-rke2-vmw"}
    assert all(p.startswith("/data/") for p in (s.store_path, s.audit_path, s.output_dir + "/"))


def test_live_without_context_is_fine_only_in_cluster():
    base = {"environment": {"name": "x", "kind": "live"}, "kubernetes": {"enabled": True}}
    with pytest.raises(ValueError, match="pin kubernetes.context"):
        Settings.model_validate(base)
    Settings.model_validate({**base, "kubernetes": {"enabled": True, "in_cluster": True}})


def test_load_kube_never_falls_back(monkeypatch):
    calls = []
    from kubernetes import config

    monkeypatch.setattr(config, "load_incluster_config", lambda: calls.append("incluster"))
    monkeypatch.setattr(config, "load_kube_config", lambda **kw: calls.append(("kubeconfig", kw["context"])))
    kcollector.load_kube("x.kubeconfig", "ctx", in_cluster=False)
    kcollector.load_kube(None, None, in_cluster=True)
    assert calls == [("kubeconfig", "ctx"), "incluster"]


def test_with_labels_adds_matchers_to_every_selector():
    q = with_labels('sum(a{ns="x"}) / sum(b{})', {"cluster": "dc01"})
    assert q == 'sum(a{cluster="dc01",ns="x"}) / sum(b{cluster="dc01"})'
    assert with_labels("a{x=\"1\"}", {}) == 'a{x="1"}'
    assert with_labels("a{}", {"c": 'q"z'}) == 'a{c="q\\"z"}'
    for tmpl, _ in QUERIES.values():
        out = with_labels(tmpl.format(ns="n", pods="p.*"), {"cluster": "dc01"})
        assert out.count('cluster="dc01"') == tmpl.count("{{")


@respx.mock
def test_prometheus_collector_sends_cluster_label():
    route = respx.get("http://prom.test/api/v1/query_range").mock(
        return_value=httpx.Response(200, json={"data": {"result": []}}))
    col = PrometheusCollector("http://prom.test", client=httpx.AsyncClient(), labels={"cluster": "dc01"})
    alert = Alert(labels={"alertname": "X", "namespace": "n", "pod": "p-1"})
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    asyncio.run(col.collect(alert, Target(namespace="n", pod="p-1"), Window(now - timedelta(minutes=5), now),
                            IncidentContext()))
    assert route.calls and all('cluster="dc01"' in str(c.request.url.params["query"]) for c in route.calls)


def _docs(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((DEPLOY / name).read_text(encoding="utf-8")) if d]


def test_deployment_is_pinned_to_monitoring_nodes_and_locked_down():
    (dep,) = _docs("deployment.yaml")
    spec = dep["spec"]["template"]["spec"]
    assert dep["spec"]["replicas"] == 1 and dep["spec"]["strategy"]["type"] == "Recreate"
    assert spec["serviceAccountName"] == "aiops-copilot-ro"
    assert spec["nodeSelector"] == {"workload": "monitoring"}
    assert {"key": "dedicated", "operator": "Equal", "value": "monitoring", "effect": "NoSchedule"} \
        in spec["tolerations"]
    (c,) = spec["containers"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert spec["securityContext"]["runAsNonRoot"] is True


def test_kustomization_lists_existing_files():
    k = yaml.safe_load((DEPLOY / "kustomization.yaml").read_text(encoding="utf-8"))
    assert k["namespace"] == "aiops-system"
    for f in k["resources"]:
        assert (DEPLOY / f).exists(), f
    assert k["configMapGenerator"][0]["files"] == ["config.yaml"]  # copied from config.example.yaml
    assert (DEPLOY / "ingress.yaml").exists()
