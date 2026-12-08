"""The `collectors:` list: GitOps history, Splunk / Datadog / Dynatrace, CI/CD runs, and their signals."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from aiops_copilot.collectors import ExternalCollector, Window
from aiops_copilot.config import CollectorConfig, Settings
from aiops_copilot.models import Alert, IncidentContext, Target
from aiops_copilot.preprocess.signals import detect_signals, deterministic_rca

END = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WINDOW = Window(start=END - timedelta(minutes=30), end=END)
ALERT = Alert(labels={"alertname": "KubePodCrashLooping", "namespace": "shop", "app": "checkout"})
TARGET = Target(namespace="shop", workload="checkout-api")


def collect(cfg: dict, target: Target = TARGET) -> IncidentContext:
    ctx = IncidentContext()
    asyncio.run(ExternalCollector(CollectorConfig(**cfg)).collect(ALERT, target, WINDOW, ctx))
    return ctx


def iso(minutes_before: int) -> str:
    return (END - timedelta(minutes=minutes_before)).isoformat().replace("+00:00", "Z")


def test_config_validation():
    with pytest.raises(ValueError):
        CollectorConfig(name="x", kind="newrelic")
    with pytest.raises(ValueError):
        Settings(collectors=[{"name": "a", "kind": "argocd"}, {"name": "a", "kind": "jenkins"}])


@respx.mock
def test_argocd_history_and_state(monkeypatch):
    monkeypatch.setenv("ARGO", "t")
    route = respx.get("https://argocd.example.com/api/v1/applications/checkout-api").mock(
        return_value=httpx.Response(200, json={"status": {
            "history": [{"deployedAt": iso(600), "revision": "aaaaaaaaaaaa"},
                        {"deployedAt": iso(10), "revision": "bbbbbbbbbbbbbb", "source": {"path": "apps/checkout"}}],
            "sync": {"status": "OutOfSync"}, "health": {"status": "Degraded"},
            "operationState": {"phase": "Failed", "message": "hook failed"}}}))
    ctx = collect({"name": "argo", "kind": "argocd", "url": "https://argocd.example.com", "token_env": "ARGO",
                   "params": {"application": "{{ target.workload }}"}})
    assert route.calls[0].request.headers["authorization"] == "Bearer t"
    assert [c.revision for c in ctx.changes] == ["bbbbbbbbbb"]  # the old one is outside the lookback
    assert "apps/checkout" in ctx.changes[0].description
    kinds = {f.kind for f in ctx.findings}
    assert kinds == {"recent_deploy", "gitops_out_of_sync", "gitops_degraded", "gitops_sync_failed"}


@respx.mock
def test_missing_params_skip_and_errors_are_recorded(monkeypatch):
    ctx = collect({"name": "argo", "kind": "argocd", "url": "https://argocd.example.com", "token_env": "ARGO",
                   "params": {"application": "{{ target.workload }}"}}, target=Target(namespace="shop"))
    assert ctx.errors == [] and ctx.changes == []
    ctx = collect({"name": "argo", "kind": "argocd", "url": "https://argocd.example.com", "token_env": "NOPE",
                   "params": {"application": "x"}})
    assert "NOPE" in ctx.errors[0]
    ctx = collect({"name": "argo", "kind": "argocd", "url": "https://a", "namespaces": ["other"],
                   "params": {"application": "x"}})
    assert ctx.errors == []  # filtered out by namespace


def test_flux_helmrelease(monkeypatch):
    import kubernetes

    obj = {"status": {"history": [{"chartVersion": "1.4.2", "lastDeployed": iso(5), "status": "deployed"}],
                      "conditions": [{"type": "Ready", "status": "False", "message": "install retries exhausted",
                                      "lastTransitionTime": iso(4)}]}}

    class FakeApi:
        def __init__(self, _c=None):
            pass

        def get_namespaced_custom_object(self, group, version, namespace, plural, name):
            assert (group, plural, namespace, name) == ("helm.toolkit.fluxcd.io", "helmreleases", "apps",
                                                        "checkout-api")
            return obj

    monkeypatch.setattr(kubernetes.client, "CustomObjectsApi", FakeApi)
    monkeypatch.setattr(kubernetes.config, "new_client_from_config", lambda *a, **k: object())
    ctx = collect({"name": "flux", "kind": "flux",
                   "params": {"kind": "HelmRelease", "name": "{{ target.workload }}", "namespace": "apps"}})
    assert ctx.changes[0].revision == "1.4.2"
    assert {f.kind for f in ctx.findings} == {"recent_deploy", "gitops_sync_failed"}


@respx.mock
def test_splunk_datadog_dynatrace(monkeypatch):
    for k in ("SPLUNK", "DD_API", "DD_APP", "DT"):
        monkeypatch.setenv(k, k.lower())
    splunk = respx.post("https://splunk.example.com:8089/services/search/v2/jobs/export").mock(
        return_value=httpx.Response(200, text='{"result": {"_raw": "newest error"}}\n'
                                              '{"result": {"_raw": "older line"}}\n{"preview": false}\n'))
    ctx = collect({"name": "splunk", "kind": "splunk", "url": "https://splunk.example.com:8089", "token_env": "SPLUNK",
                   "params": {"query": 'index=k8s namespace="{{ target.namespace }}" "{{ target.workload }}"'}})
    form = splunk.calls[0].request.content.decode()
    assert "search+index%3Dk8s" in form and "checkout-api" in form and "output_mode=json" in form
    assert ctx.log_lines == ["older line", "newest error"]

    logs = respx.post("https://api.datadoghq.eu/api/v2/logs/events/search").mock(return_value=httpx.Response(
        200, json={"data": [{"attributes": {"message": "b"}}, {"attributes": {"message": "a"}}]}))
    respx.get("https://api.datadoghq.eu/api/v1/query").mock(return_value=httpx.Response(
        200, json={"series": [{"pointlist": [[1, 0.5], [2, 0.9], [3, 0.7]]}]}))
    ctx = collect({"name": "dd", "kind": "datadog", "url": "https://api.datadoghq.eu", "token_env": "DD_API",
                   "app_key_env": "DD_APP", "params": {"metrics": {"cpu": "avg:kubernetes.cpu.usage.total{*}"}}})
    body = json.loads(logs.calls[0].request.content)
    assert body["filter"]["query"] == "kube_namespace:shop kube_deployment:checkout-api"
    assert logs.calls[0].request.headers["dd-application-key"] == "dd_app"
    assert ctx.log_lines == ["a", "b"] and (ctx.metrics[0].last, ctx.metrics[0].max) == (0.7, 0.9)

    respx.get("https://abc.live.dynatrace.com/api/v2/logs/search").mock(return_value=httpx.Response(
        200, json={"results": [{"content": "NullPointerException"}]}))
    respx.get("https://abc.live.dynatrace.com/api/v2/problems").mock(return_value=httpx.Response(200, json={
        "problems": [{"displayId": "P-1", "title": "Failure rate increase", "severityLevel": "ERROR",
                      "affectedEntities": [{"name": "checkout-api"}], "rootCauseEntity": {"name": "db-1"}},
                     {"displayId": "P-2", "title": "Other app slow", "affectedEntities": [{"name": "billing"}]}]}))
    ctx = collect({"name": "dt", "kind": "dynatrace", "url": "https://abc.live.dynatrace.com", "token_env": "DT"})
    assert ctx.log_lines == ["NullPointerException"]
    assert len(ctx.findings) == 1 and "root cause entity db-1" in ctx.findings[0].detail


@respx.mock
def test_ci_runs(monkeypatch):
    for k in ("GH", "GL", "ADO"):
        monkeypatch.setenv(k, k.lower())
    respx.get("https://api.github.com/repos/org/app/actions/workflows/deploy.yml/runs").mock(
        return_value=httpx.Response(200, json={"workflow_runs": [
            {"name": "deploy", "run_number": 41, "updated_at": iso(8), "conclusion": "success",
             "head_sha": "abcdef1234567", "html_url": "https://github.com/org/app/actions/runs/1",
             "head_branch": "main"},
            {"name": "deploy", "run_number": 40, "updated_at": iso(90), "conclusion": "failure"}]}))
    ctx = collect({"name": "gh", "kind": "github_actions", "token_env": "GH",
                   "params": {"repo": "org/app", "workflow": "deploy.yml", "deploy": ["deploy"]}})
    assert len(ctx.changes) == 2 and ctx.changes[0].revision == "abcdef1234"
    assert {f.kind for f in ctx.findings} == {"recent_deploy", "pipeline_failed"}

    respx.get("https://gitlab.example.com/api/v4/projects/group%2Fapp/pipelines").mock(return_value=httpx.Response(
        200, json=[{"id": 9, "status": "failed", "ref": "main", "sha": "123", "updated_at": iso(20)}]))
    ctx = collect({"name": "gl", "kind": "gitlab_ci", "url": "https://gitlab.example.com", "token_env": "GL",
                   "params": {"project": "group/app"}})
    assert ctx.findings[0].kind == "pipeline_failed"

    start_ms = int((END - timedelta(minutes=12)).timestamp() * 1000)
    respx.get("https://jenkins.example.com/job/ops/job/deploy/api/json").mock(return_value=httpx.Response(
        200, json={"builds": [{"number": 7, "result": "SUCCESS", "timestamp": start_ms, "duration": 60000,
                               "url": "https://jenkins.example.com/job/ops/job/deploy/7/"}]}))
    ctx = collect({"name": "jk", "kind": "jenkins", "url": "https://jenkins.example.com",
                   "params": {"job": "ops/deploy", "deploy": "*"}})
    assert ctx.findings[0].kind == "recent_deploy" and "#7" in ctx.changes[0].description

    ado = respx.get("https://dev.azure.com/org/Ops/_apis/build/builds").mock(return_value=httpx.Response(
        200, json={"value": [{"buildNumber": "20261208.3", "result": "succeeded", "finishTime": iso(15),
                              "definition": {"name": "checkout-cd"}, "sourceBranch": "refs/heads/main",
                              "_links": {"web": {"href": "https://dev.azure.com/org/Ops/_build/results?buildId=3"}}}]}))
    ctx = collect({"name": "ado", "kind": "azure_devops", "url": "https://dev.azure.com/org", "token_env": "ADO",
                   "params": {"project": "Ops", "definitions": [12], "deploy": ["checkout-cd"]}})
    assert ado.calls[0].request.url.params["definitions"] == "12"
    assert ctx.findings[0].kind == "recent_deploy" and "on main" in ctx.changes[0].description


def test_recent_deploy_or_out_of_sync_with_a_crash_loop_is_a_bad_deploy():
    from aiops_copilot.models import ContainerState, Finding

    for kind in ("recent_deploy", "gitops_out_of_sync"):
        crash = ContainerState(name="app", restart_count=6, waiting_reason="CrashLoopBackOff")
        ctx = IncidentContext(containers=[crash],
                              findings=[Finding(source="argocd", kind=kind, detail="x", weight=0.5)])
        signals = detect_signals(ctx, END)
        assert deterministic_rca(signals).category.value == "bad_deploy", kind
