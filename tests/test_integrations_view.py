"""The UI's read-only views of inputs, collectors, actions and channels."""

from __future__ import annotations

from fastapi.testclient import TestClient

from aiops_copilot.config import Settings
from aiops_copilot.integrations import actions_view, channels_view, collectors_view, inputs_view
from aiops_copilot.models import Alert, Incident, Target


class _Col:
    def __init__(self, name):
        self.name = name


def _settings(**kw) -> Settings:
    return Settings.model_validate({
        "collectors": [{"name": "argocd", "kind": "argocd", "url": "https://argo.example/api?token=x",
                        "token_env": "T_ARGO_UNSET", "namespaces": ["shop"]}],
        "actions": [{"name": "argocd-sync", "kind": "argocd_sync", "url": "https://argo.example",
                     "token_env": "T_ARGO_SYNC"}],
        "notifications": [{"name": "ops", "kind": "slack", "url": "https://hooks.slack.com/services/SECRET",
                           "severities": ["critical"]},
                          {"name": "hook", "kind": "webhook", "url": "https://hook.example/x/y"}],
        **kw,
    })


def _incident(errors=()) -> Incident:
    inc = Incident(id="i1", alert=Alert(labels={"alertname": "X"}), target=Target(namespace="shop"))
    inc.context.errors.extend(errors)
    return inc


def test_collectors_view_hides_secrets_and_counts_errors(monkeypatch):
    monkeypatch.delenv("T_ARGO_UNSET", raising=False)
    rows = collectors_view(_settings(), [_Col("loki"), _Col("argocd")],
                           [_incident(["argocd: 401 unauthorized"]), _incident()])
    loki, argo = rows
    assert loki["builtin"] and loki["values"] == "config.loki"
    assert argo["url"] == "https://argo.example"  # no path or query string
    assert argo["credentials"] == [{"env": "T_ARGO_UNSET", "set": False}]
    assert argo["errors"] == 1 and argo["last_error"].startswith("argocd:")
    assert argo["namespaces"] == ["shop"]


def test_actions_view_lists_runbooks_and_policy(monkeypatch):
    monkeypatch.setenv("T_ARGO_SYNC", "x")

    class RB:
        def __init__(self):
            from aiops_copilot.runbooks import Runbook
            self.runbooks = {"bad-deploy-rollback": Runbook.model_validate({
                "id": "bad-deploy-rollback", "title": "t", "category": "bad_deploy",
                "remediation": {"kind": "gitops_patch", "actions": [{"action": "argocd-sync"}]}})}

    v = actions_view(_settings(), RB(), [])
    a = v["actions"][0]
    assert a["runbooks"] == ["bad-deploy-rollback"]
    assert a["credentials"] == [{"env": "T_ARGO_SYNC", "set": True}]
    assert v["policy"]["autonomy_level"] == 0 and v["waiting"] == 0


def test_channels_view_never_shows_a_slack_url():
    rows = channels_view(_settings(), [{"name": "ops", "kind": "slack"}, {"name": "hook", "kind": "webhook"}])
    assert rows[0]["url"] is None and rows[0]["filters"] == {"severities": ["critical"]}
    assert rows[1]["url"] == "https://hook.example"
    assert "SECRET" not in str(rows)


def test_inputs_view_adds_settings():
    s = Settings.model_validate({"inputs": [{"name": "dt", "kind": "dynatrace", "mode": "poll",
                                             "url": "https://abc.live.dynatrace.com/api", "interval_s": 60,
                                             "severities": ["critical"]}]})
    row = inputs_view(s, [{"name": "dt", "kind": "dynatrace", "mode": "poll", "received": 0}])[0]
    assert row["url"] == "https://abc.live.dynatrace.com" and row["interval_s"] == 60
    assert row["filters"] == {"severities": ["critical"]}


def test_endpoints():
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.runbooks import RunbookStore
    from aiops_copilot.server import create_app
    from aiops_copilot.store import Store
    pipe = Pipeline(_settings(), [_Col("argocd")], RunbookStore([]))
    with TestClient(create_app(pipe, store=Store(":memory:"))) as c:
        assert c.get("/api/collectors").json()[0]["name"] == "argocd"
        assert c.get("/api/actions").json()["actions"][0]["name"] == "argocd-sync"
        assert c.get("/api/inputs").status_code == 200
