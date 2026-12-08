"""Approved actions: config guardrails, planning, every adapter, the pipeline and the approval API."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from aiops_copilot.actions import ActionRunner
from aiops_copilot.audit import AuditLog
from aiops_copilot.config import ActionConfig, NotificationConfig, Settings
from aiops_copilot.models import ActionStep, Alert, Category, Incident, RCAResult, Target
from aiops_copilot.notify import NotificationHub
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.runbooks import Runbook, RunbookStore


def run(coro):
    return asyncio.run(coro)


def incident(confidence=0.9) -> Incident:
    return Incident(id="20261208-120000-act001",
                    alert=Alert(labels={"alertname": "KubePodCrashLooping", "namespace": "shop", "severity": "critical",
                                        "service": "checkout"}),
                    target=Target(namespace="shop", workload="checkout-api"),
                    analysis=RCAResult(category=Category.BAD_DEPLOY, root_cause="bad image", confidence=confidence,
                                       runbook_id="bad-deploy-rollback"))


RUNBOOK = Runbook.model_validate({
    "id": "bad-deploy-rollback", "title": "Roll back", "category": "bad_deploy",
    "remediation": {"kind": "manual", "actions": [
        {"action": "argocd-sync", "params": {"prune": True}},
        {"action": "rollback-hook"},
        {"action": "not-configured"},
    ]},
})

ACTIONS = [
    ActionConfig(name="argocd-sync", kind="argocd_sync", url="https://argocd.example.com", token_env="ARGO_TOKEN",
                 params={"application": "{{ target.workload }}", "prune": False}),
    ActionConfig(name="rollback-hook", kind="webhook", url="https://hooks.example.com/rollback",
                 params={"app": "{{ target.workload }}", "ns": "{{ target.namespace }}",
                         "svc": "{{ labels.service }}"}),
]


def test_config_levels_and_guardrails():
    with pytest.raises(ValueError):
        Settings(policy={"autonomy_level": 4})
    with pytest.raises(ValueError):
        ActionConfig(name="x", kind="kubectl_apply")
    with pytest.raises(ValueError):
        Settings(actions=[{"name": "a", "kind": "webhook"}, {"name": "a", "kind": "webhook"}])
    live = {"name": "prod", "kind": "live"}
    with pytest.raises(ValueError, match="allow_actions"):
        Settings(environment=live, kubernetes={"in_cluster": True}, policy={"autonomy_level": 2})
    with pytest.raises(ValueError, match="allow_auto_actions"):
        Settings(environment={**live, "allow_actions": True}, kubernetes={"in_cluster": True},
                 policy={"autonomy_level": 3})
    Settings(environment={**live, "allow_actions": True, "allow_auto_actions": True},
             kubernetes={"in_cluster": True}, policy={"autonomy_level": 3})


def test_plan_fills_params_and_applies_the_allow_list():
    runner = ActionRunner(ACTIONS)
    steps = runner.plan(incident(), RUNBOOK, [], auto=False)
    assert [s.action for s in steps] == ["argocd-sync", "rollback-hook"]  # not-configured left out
    assert steps[0].params == {"application": "checkout-api", "prune": True}  # runbook overrides config
    assert steps[1].params == {"app": "checkout-api", "ns": "shop", "svc": "checkout"}
    assert all(s.status == "awaiting_approval" for s in steps)
    auto = runner.plan(incident(), RUNBOOK, ["bad-deploy-rollback:argocd-sync"], auto=True)
    assert [(s.status, s.auto, s.decided_by) for s in auto] == [("approved", True, "policy"),
                                                                ("awaiting_approval", False, None)]
    assert all(s.status == "approved" for s in runner.plan(incident(), RUNBOOK, ["bad-deploy-rollback:*"], auto=True))
    # Allow-listed but level 2: still waits.
    assert runner.plan(incident(), RUNBOOK, ["bad-deploy-rollback:*"], auto=False)[0].status == "awaiting_approval"


@respx.mock
def test_run_plan_in_order_and_stop_at_failure(monkeypatch):
    monkeypatch.setenv("ARGO_TOKEN", "t")
    argo = respx.post("https://argocd.example.com/api/v1/applications/checkout-api/sync").mock(
        return_value=httpx.Response(200, json={}))
    hook = respx.post("https://hooks.example.com/rollback").mock(return_value=httpx.Response(500, text="nope"))
    runner = ActionRunner(ACTIONS)
    inc = incident()
    inc.action_plan = runner.plan(inc, RUNBOOK, [], auto=False)
    assert run(runner.run_plan(inc)) == []  # nothing approved yet
    for s in inc.action_plan:
        s.status = "approved"
    inc.action_plan.append(ActionStep(id="s9", action="rollback-hook", kind="webhook", status="approved"))
    ran = run(runner.run_plan(inc))
    assert [s.status for s in ran] == ["succeeded", "failed"]
    assert inc.action_plan[2].status == "approved"  # after the failure: not run
    assert json.loads(argo.calls[0].request.content) == {"prune": True, "dryRun": False}
    assert argo.calls[0].request.headers["authorization"] == "Bearer t"
    assert json.loads(hook.calls[0].request.content) == {"app": "checkout-api", "ns": "shop", "svc": "checkout"}
    assert "HTTP 500" in ran[1].detail and ran[0].url == "https://argocd.example.com/applications/checkout-api"


@respx.mock
def test_ci_and_automation_adapters(monkeypatch):
    for k in ("AWX", "GH", "GL", "ADO", "JENKINS"):
        monkeypatch.setenv(k, f"{k.lower()}-secret")
    awx = respx.post("https://awx.example.com/api/v2/job_templates/42/launch/").mock(
        return_value=httpx.Response(201, json={"job": 77}))
    gh = respx.post("https://api.github.com/repos/org/app/actions/workflows/rollback.yml/dispatches").mock(
        return_value=httpx.Response(204))
    gl = respx.post("https://gitlab.example.com/api/v4/projects/group%2Fapp/trigger/pipeline").mock(
        return_value=httpx.Response(201, json={"id": 5,
                                               "web_url": "https://gitlab.example.com/group/app/-/pipelines/5"}))
    jk = respx.post("https://jenkins.example.com/job/ops/job/rollback/buildWithParameters").mock(
        return_value=httpx.Response(201, headers={"Location": "https://jenkins.example.com/queue/item/9/"}))
    ado = respx.post("https://dev.azure.com/myorg/Ops/_apis/pipelines/7/runs").mock(
        return_value=httpx.Response(200, json={"id": 3, "_links": {"web": {"href": "https://dev.azure.com/r/3"}}}))
    runner = ActionRunner([
        ActionConfig(name="awx", kind="ansible_job", url="https://awx.example.com", token_env="AWX"),
        ActionConfig(name="gh", kind="github_workflow", token_env="GH"),
        ActionConfig(name="gl", kind="gitlab_pipeline", url="https://gitlab.example.com", token_env="GL"),
        ActionConfig(name="jk", kind="jenkins_job", url="https://jenkins.example.com",
                     auth={"username": "aiops", "password_env": "JENKINS"}),
        ActionConfig(name="ado", kind="azure_devops_pipeline", url="https://dev.azure.com/myorg", token_env="ADO"),
    ])

    def step(action, kind, **params):
        return run(runner.run_step(ActionStep(id="s1", action=action, kind=kind, params=params, status="approved")))

    s = step("awx", "ansible_job", job_template=42, extra_vars={"host": "app01"}, limit="app01")
    assert s.status == "succeeded" and s.url.endswith("/jobs/playbook/77")
    assert json.loads(awx.calls[0].request.content) == {"extra_vars": {"host": "app01"}, "limit": "app01"}
    s = step("gh", "github_workflow", repo="org/app", workflow="rollback.yml", ref="main", inputs={"app": "x"})
    assert s.status == "succeeded"
    assert json.loads(gh.calls[0].request.content) == {"ref": "main", "inputs": {"app": "x"}}
    s = step("gl", "gitlab_pipeline", project="group/app", variables={"APP": "x"})
    form = gl.calls[0].request.content.decode()
    assert s.url.endswith("/pipelines/5") and "token=gl-secret" in form and "variables%5BAPP%5D=x" in form
    s = step("jk", "jenkins_job", job="ops/rollback", parameters={"APP": "x"})
    assert s.url == "https://jenkins.example.com/queue/item/9/"
    assert jk.calls[0].request.headers["authorization"].startswith("Basic ")
    s = step("ado", "azure_devops_pipeline", project="Ops", pipeline_id=7, branch="main", variables={"APP": "x"})
    body = json.loads(ado.calls[0].request.content)
    assert body["resources"]["repositories"]["self"]["refName"] == "refs/heads/main"
    assert body["variables"] == {"APP": {"value": "x"}} and ado.calls[0].request.url.params["api-version"] == "7.1"
    assert s.url == "https://dev.azure.com/r/3"
    bad = step("gh", "github_workflow", repo="org/app")
    assert bad.status == "failed" and "workflow" in bad.detail


def test_flux_reconcile_patches_only_the_annotation(monkeypatch):
    calls = []

    class FakeApi:
        def __init__(self, _client=None):
            pass

        def patch_namespaced_custom_object(self, group, version, namespace, plural, name, body):
            calls.append((group, version, namespace, plural, name, body))

    import kubernetes

    monkeypatch.setattr(kubernetes.client, "CustomObjectsApi", FakeApi)
    monkeypatch.setattr(kubernetes.config, "new_client_from_config", lambda *a, **k: object())
    runner = ActionRunner([ActionConfig(name="flux", kind="flux_reconcile", kubeconfig="/tmp/kc")])
    s = run(runner.run_step(ActionStep(id="s1", action="flux", kind="flux_reconcile", status="approved",
                                       params={"kind": "HelmRelease", "name": "checkout", "namespace": "apps"})))
    assert s.status == "succeeded"
    group, version, ns, plural, name, body = calls[0]
    assert (group, plural, ns, name) == ("helm.toolkit.fluxcd.io", "helmreleases", "apps", "checkout")
    assert list(body["metadata"]["annotations"]) == ["reconcile.fluxcd.io/requestedAt"]


def _pipeline(settings, runbooks, level, auto=(), hook_url="https://hooks.example.com/chat"):
    settings.policy.autonomy_level = level
    settings.policy.auto_approve = list(auto)
    store = RunbookStore([*runbooks.runbooks.values()])
    store.runbooks[RUNBOOK.id] = RUNBOOK
    hub = NotificationHub([NotificationConfig(name="chat", kind="webhook", url=hook_url, events=["*"])])
    return Pipeline(settings, [], store, notifier=hub, audit=AuditLog(settings.audit_path),
                    runner=ActionRunner(ACTIONS))


@respx.mock
def test_pipeline_level_2_waits_and_level_3_runs_allow_listed(settings, runbooks, monkeypatch):
    monkeypatch.setenv("ARGO_TOKEN", "t")
    chat = respx.post("https://hooks.example.com/chat").mock(return_value=httpx.Response(200))
    argo = respx.post("https://argocd.example.com/api/v1/applications/checkout-api/sync").mock(
        return_value=httpx.Response(200, json={}))
    pipe = _pipeline(settings, runbooks, level=2)
    inc = incident()
    run(pipe._act(inc))
    assert [s.status for s in inc.action_plan] == ["awaiting_approval", "awaiting_approval"]
    assert not argo.called
    events = [json.loads(c.request.content)["event"] for c in chat.calls]
    assert events == ["incident.opened", "action.awaiting_approval"]

    pipe = _pipeline(settings, runbooks, level=3, auto=["bad-deploy-rollback:argocd-sync"])
    inc = incident()
    run(pipe._act(inc))
    assert [s.status for s in inc.action_plan] == ["succeeded", "awaiting_approval"] and argo.called
    assert "allow-listed" in json.loads(chat.calls[2].request.content)["text"]

    low = incident(confidence=0.2)
    run(_pipeline(settings, runbooks, level=2)._act(low))
    assert low.action_plan == [] and any("No action plan" in n for n in low.analysis.notes)
    level1 = incident()
    run(_pipeline(settings, runbooks, level=1)._act(level1))
    assert level1.action_plan == []


@respx.mock
def test_approve_and_reject_api(settings, runbooks, monkeypatch):
    from aiops_copilot.server import create_app
    from aiops_copilot.store import Store
    from aiops_copilot.verify import Verifier

    monkeypatch.setenv("ARGO_TOKEN", "t")
    chat = respx.post("https://hooks.example.com/chat").mock(return_value=httpx.Response(200))
    respx.post("https://argocd.example.com/api/v1/applications/checkout-api/sync").mock(
        return_value=httpx.Response(200, json={}))
    respx.post("https://hooks.example.com/rollback").mock(return_value=httpx.Response(200))
    pipe = _pipeline(settings, runbooks, level=2)
    store = Store(":memory:")
    inc = incident()
    inc.action_plan = pipe.runner.plan(inc, RUNBOOK, [], auto=False)
    store.save_incident(inc)
    other = incident()
    other.id = "20261208-120000-act002"
    other.action_plan = pipe.runner.plan(other, RUNBOOK, [], auto=False)
    store.save_incident(other)
    verifier = Verifier(settings.verification, store, audit=pipe.audit)
    with TestClient(create_app(pipe, store=store, verifier=verifier)) as client:
        r = client.post(f"/api/incidents/{inc.id}/actions/approve", json={"steps": ["s1"], "note": "go"})
        assert r.status_code == 200
        plan = r.json()["action_plan"]
        assert [s["status"] for s in plan] == ["succeeded", "awaiting_approval"] and plan[0]["decided_by"] == "operator"
        assert r.json()["verification"] is None  # s2 still open
        r = client.post(f"/api/incidents/{inc.id}/actions/approve", json={})
        assert [s["status"] for s in r.json()["action_plan"]] == ["succeeded", "succeeded"]
        assert r.json()["verification"]["status"] == "watching"
        assert client.post(f"/api/incidents/{inc.id}/actions/approve", json={}).status_code == 409
        r = client.post(f"/api/incidents/{other.id}/actions/reject", json={"note": "not now"})
        assert {s["status"] for s in r.json()["action_plan"]} == {"rejected"}
        for _ in range(50):
            if len(chat.calls) >= 3:
                break
            time.sleep(0.02)
        events = [json.loads(c.request.content)["event"] for c in chat.calls]
        assert "action.succeeded" in events and "action.awaiting_approval" in events
    trail = [e["event"] for e in pipe.audit.events(inc.id)]
    assert trail.count("action_approved") == 2 and trail.count("action_run") == 2 and "fix_applied" in trail
    assert "action_rejected" in [e["event"] for e in pipe.audit.events(other.id)]


def test_extra_runbook_dir_overrides(tmp_path, root):
    (tmp_path / "site.yaml").write_text(
        "- id: bad-deploy-rollback\n  title: Site rollback\n  category: bad_deploy\n"
        "  remediation:\n    kind: manual\n    actions: [{action: argocd-sync}]\n", encoding="utf-8")
    store = RunbookStore.from_dir(root / "runbooks", tmp_path)
    rb = store.get("bad-deploy-rollback")
    assert rb.title == "Site rollback" and rb.remediation.actions[0].action == "argocd-sync"
    assert store.get("oom-increase-memory") is not None
