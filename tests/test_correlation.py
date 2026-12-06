"""Alert grouping: one problem, one incident, one analysis, one notification."""

from __future__ import annotations

import time
from datetime import timedelta

from fastapi.testclient import TestClient

from aiops_copilot.audit import AuditLog
from aiops_copilot.collectors import FixtureCollector
from aiops_copilot.config import CorrelationConfig
from aiops_copilot.correlate import Correlator, alert_labels
from aiops_copilot.models import Alert, IncidentContext, utcnow
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app
from aiops_copilot.store import Store


def alert(name: str, fp: str, **labels) -> Alert:
    return Alert(labels={"alertname": name, **labels}, fingerprint=fp)


def test_same_workload_joins_one_group():
    c = Correlator(CorrelationConfig())
    first = c.assign(alert("KubePodCrashLooping", "a", namespace="demo", pod="api-7d9f8b6c5d-x2k4q"))
    second = c.assign(alert("KubePodNotReady", "b", namespace="demo", pod="api-7d9f8b6c5d-z9z9z"))
    third = c.assign(alert("KubeDeploymentReplicasMismatch", "c", namespace="demo", deployment="api"))
    assert first.new and not second.new and not third.new
    assert first.group.id == second.group.id == third.group.id
    assert first.group.count == 3 and "workload" in second.reason


def test_alerts_from_one_failing_node_join_through_topology():
    c = Correlator(CorrelationConfig())
    node = c.assign(alert("KubeNodeNotReady", "n", node="worker-3"))
    pod = c.assign(alert("KubePodNotReady", "p", namespace="shop", pod="cart-6d9c8b7f5d-z7x1c", node="worker-3"))
    assert node.new and not pod.new and pod.reason == "same node worker-3"


def test_window_expiry_opens_a_new_group():
    c = Correlator(CorrelationConfig(window_minutes=10))
    now = utcnow()
    a = c.assign(alert("HostDown", "h1", host="db01"), now)
    b = c.assign(alert("HostDown", "h2", host="db01"), now + timedelta(minutes=30))
    assert a.new and b.new and a.group.id != b.group.id


def test_storm_becomes_one_incident():
    c = Correlator(CorrelationConfig(storm_threshold=3))
    decisions = [c.assign(alert("TargetDown", f"t{i}", service=f"svc-{i}")) for i in range(8)]
    new = [d for d in decisions if d.new]
    assert len(new) == 4  # three ordinary groups, then one storm group takes the rest
    assert new[-1].group.storm and all(d.group.storm for d in decisions[4:])


def test_group_resolves_when_its_last_alert_clears():
    c = Correlator(CorrelationConfig())
    a, b = alert("X", "1", vm="app01"), alert("Y", "2", vm="app01")
    c.assign(a)
    c.assign(b)
    assert c.resolve(a) is None
    assert c.resolve(b).status == "resolved"


def test_derived_labels():
    lb = alert_labels(alert("NodeDown", "x", instance="10.0.0.5:9100"))
    assert lb["host"] == "10.0.0.5"
    assert alert_labels(alert("X", "y", namespace="a", pod="web-7d9f8b6c5d-x2k4q"))["workload"] == "web"


def test_groups_survive_a_restart(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    Correlator(CorrelationConfig(), store).assign(alert("X", "1", vm="app01"))
    again = Correlator(CorrelationConfig(), store).assign(alert("Y", "2", vm="app01"))
    assert not again.new


def test_server_analyses_and_notifies_a_storm_once(settings, runbooks):
    ctx = IncidentContext()
    pipe = Pipeline(settings, [FixtureCollector(ctx, "api")], runbooks, audit=AuditLog(settings.audit_path))
    calls = []
    original = pipe.run

    async def counting(a, received_at=None):
        calls.append(a.name)
        return await original(a, received_at=received_at)

    pipe.run = counting
    store = Store(":memory:")
    client = TestClient(create_app(pipe, store=store))
    payload = {"alerts": [
        {"labels": {"alertname": n, "namespace": "demo", "pod": f"api-7d9f8b6c5d-{i:05d}"}, "fingerprint": f"f{i}"}
        for i, n in enumerate(["KubePodCrashLooping", "KubePodNotReady", "KubeContainerWaiting",
                               "KubeDeploymentReplicasMismatch", "KubePodCrashLooping"])]}
    r = client.post("/webhook/alertmanager", json=payload).json()
    assert len(r["accepted"]) == 1 and len(r["grouped"]) == 4
    for _ in range(50):
        if store.incidents():
            break
        time.sleep(0.05)
    inc = store.incidents()[0]
    assert calls == ["KubePodCrashLooping"]
    detail = client.get(f"/api/incidents/{inc.id}").json()
    assert detail["group"]["count"] == 5
    decisions = {a["decision"] for a in store.alerts()}
    assert decisions == {"analysed", "grouped"}
