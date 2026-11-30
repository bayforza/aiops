"""Two environments: layered config, live guardrails, Alertmanager pull mode, auth, doctor."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from aiops_copilot.alertsource import AlertmanagerPoller, from_v2, wanted
from aiops_copilot.config import AlertSourceConfig, HttpAuth, Settings, load_settings, read_layered
from aiops_copilot.doctor import check_kubernetes
from aiops_copilot.httpclient import build_client
from aiops_copilot.models import Alert
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app

AM = "http://am.test"


# Layered config ---------------------------------------------------------------------------------

def test_extends_merges_maps_and_replaces_lists(tmp_path):
    (tmp_path / "base.yaml").write_text(
        "llm: {model: big, timeout_s: 100}\nalert_source: {exclude_namespaces: [a, b]}\n", encoding="utf-8")
    (tmp_path / "env.yaml").write_text(
        "extends: base.yaml\nllm: {model: small}\nalert_source: {exclude_namespaces: [c]}\n", encoding="utf-8")
    data = read_layered(tmp_path / "env.yaml")
    assert data["llm"] == {"model": "small", "timeout_s": 100}
    assert data["alert_source"]["exclude_namespaces"] == ["c"]
    assert "extends" not in data


def test_extends_loop_is_an_error(tmp_path):
    (tmp_path / "a.yaml").write_text("extends: b.yaml\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("extends: a.yaml\n", encoding="utf-8")
    with pytest.raises(ValueError, match="loop"):
        read_layered(tmp_path / "a.yaml")


def test_missing_config_file_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "nope.yaml")


def test_utf8_config_reads_on_any_platform(tmp_path):
    (tmp_path / "c.yaml").write_text("environment: {name: 'İstanbul-şube'}\n", encoding="utf-8")
    assert load_settings(tmp_path / "c.yaml").environment.name == "İstanbul-şube"


def test_shipped_environments_load(root):
    mac = load_settings(root / "environments" / "mac.yaml")
    assert (mac.environment.kind, mac.kubernetes.context, mac.alert_source.mode) == ("lab", "kind-aiops", "webhook")
    assert mac.llm.model == "qwen2.5:7b-instruct"  # from base.yaml
    ops = load_settings(root / "environments" / "ops.example.yaml")
    assert ops.environment.kind == "live"
    assert ops.alert_source.mode == "poll"
    assert ops.server.host == "127.0.0.1"
    assert ops.gitops.dry_run and not ops.cloud.enabled
    assert mac.store_path != ops.store_path  # the two environments never share incidents


# Live guardrails --------------------------------------------------------------------------------

LIVE = {"environment": {"name": "ops", "kind": "live"}, "kubernetes": {"context": "ops-ro"}}


def test_live_environment_validates():
    assert Settings.model_validate(LIVE).environment.kind == "live"


@pytest.mark.parametrize("change, message", [
    ({"gitops": {"dry_run": False}}, "dry_run"),
    ({"cloud": {"enabled": True}}, "allow_cloud"),
    ({"kubernetes": {"context": None}}, "pin kubernetes.context"),
])
def test_live_guardrails(change, message):
    with pytest.raises(ValueError, match=message):
        Settings.model_validate({**LIVE, **change})


def test_live_unlocks_are_explicit():
    s = Settings.model_validate({**LIVE, "gitops": {"dry_run": False}, "cloud": {"enabled": True},
                                 "environment": {"name": "ops", "kind": "live", "allow_pull_requests": True,
                                                 "allow_cloud": True}})
    assert not s.gitops.dry_run and s.cloud.enabled


def test_lab_has_no_guardrails():
    s = Settings.model_validate({"gitops": {"dry_run": False}, "kubernetes": {"context": None}})
    assert s.environment.kind == "lab"


# Alertmanager pull mode -------------------------------------------------------------------------

def v2(name: str, ns: str, fp: str, severity: str = "critical") -> dict:
    return {"labels": {"alertname": name, "namespace": ns, "severity": severity},
            "annotations": {"summary": name}, "startsAt": "2026-11-30T10:00:00Z", "fingerprint": fp,
            "status": {"state": "active"}}


def test_from_v2():
    a = from_v2(v2("KubePodCrashLooping", "payments", "f1"))
    assert (a.name, a.status, a.fingerprint, a.labels["namespace"]) == ("KubePodCrashLooping", "firing", "f1",
                                                                         "payments")


def test_filters():
    cfg = AlertSourceConfig(namespaces=["payments"], severities=["critical"])
    assert wanted(from_v2(v2("A", "payments", "1")), cfg)
    assert not wanted(from_v2(v2("A", "gateway", "1")), cfg)
    assert not wanted(from_v2(v2("A", "payments", "1", severity="info")), cfg)
    assert not wanted(from_v2(v2("A", "kube-system", "1")), AlertSourceConfig(exclude_namespaces=["kube-system"]))


@respx.mock
def test_poller_reports_new_and_resolved_alerts():
    route = respx.get(f"{AM}/api/v2/alerts")
    route.side_effect = [
        httpx.Response(200, json=[v2("A", "payments", "f1"), v2("B", "kube-system", "f2")]),
        httpx.Response(200, json=[v2("A", "payments", "f1"), v2("C", "payments", "f3")]),
        httpx.Response(200, json=[v2("C", "payments", "f3")]),
    ]
    poller = AlertmanagerPoller(AlertSourceConfig(alertmanager_url=AM, exclude_namespaces=["kube-system"]))

    new, gone = asyncio.run(poller.poll_once())
    assert [a.fingerprint for a in new] == ["f1"] and gone == []
    new, gone = asyncio.run(poller.poll_once())  # f1 still firing: not analysed again
    assert [a.fingerprint for a in new] == ["f3"] and gone == []
    new, gone = asyncio.run(poller.poll_once())
    assert new == [] and [(a.fingerprint, a.status) for a in gone] == [("f1", "resolved")]
    params = route.calls[0].request.url.params
    assert (params["active"], params["silenced"], params["inhibited"]) == ("true", "false", "false")


class FakePoller:
    def __init__(self, batches):
        self.batches = list(batches)

    async def poll_once(self):
        return self.batches.pop(0) if self.batches else ([], [])


def test_server_ingests_polled_alerts(settings, runbooks):
    settings.alert_source.interval_s = 0.01
    pipeline = Pipeline(settings, [], runbooks)
    alert = Alert(labels={"alertname": "KubePodCrashLooping", "namespace": "payments", "pod": "api-1"},
                  fingerprint="f1")
    app = create_app(pipeline, poller=FakePoller([([alert], [])]))
    with TestClient(app) as client:
        deadline = time.time() + 5
        while time.time() < deadline and not client.get("/api/incidents").json():
            time.sleep(0.05)
        assert client.get("/api/incidents").json()[0]["alert"] == "KubePodCrashLooping"
        info = client.get("/api/info").json()
        assert info["environment"]["name"] == "local"
        assert info["alert_source"]["poll"]["polls"] >= 1
        assert info["alert_source"]["poll"]["last_error"] is None


# HTTP auth ---------------------------------------------------------------------------------------

def test_build_client_bearer_and_headers(monkeypatch):
    monkeypatch.setenv("T", "s3cret")
    c = build_client(HttpAuth(token_env="T", headers={"X-Scope-OrgID": "ops"}))
    assert c.headers["Authorization"] == "Bearer s3cret"
    assert c.headers["X-Scope-OrgID"] == "ops"


def test_build_client_missing_secret_is_explicit(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(RuntimeError, match="NOPE"):
        build_client(HttpAuth(token_env="NOPE"))


# doctor ------------------------------------------------------------------------------------------

class FakeAuth:
    def __init__(self, allowed: set[str]):
        self.allowed = allowed

    def create_self_subject_access_review(self, review):
        a = review.spec.resource_attributes
        key = f"{a.verb} {a.resource}"
        return SimpleNamespace(status=SimpleNamespace(allowed=key in self.allowed))


class FakeCore:
    def list_namespace(self, limit=None):
        return []


def test_doctor_accepts_read_only_credentials():
    s = Settings.model_validate(LIVE)
    checks = check_kubernetes(s, FakeAuth(set()), FakeCore())
    assert all(c.ok for c in checks)


def test_doctor_fails_live_with_write_credentials():
    s = Settings.model_validate(LIVE)
    ro = check_kubernetes(s, FakeAuth({"delete pods", "get secrets"}), FakeCore())[-1]
    assert not ro.ok and ro.required and "delete pods" in ro.detail and "secrets" in ro.detail


def test_doctor_only_warns_on_lab():
    s = Settings.model_validate({"kubernetes": {"context": "kind-aiops"}})
    ro = check_kubernetes(s, FakeAuth({"create pods"}), FakeCore())[-1]
    assert not ro.ok and not ro.required
