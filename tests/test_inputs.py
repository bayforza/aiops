"""Alert inputs: every adapter turns its tool's payload into the same Alert (docs/inputs.md)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from email.message import EmailMessage

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from aiops_copilot.config import EmailRule, ImapConfig, InputConfig, Settings
from aiops_copilot.inputs import InputError, InputHub
from aiops_copilot.inputs.base import get_path, normalize_severity, tags_to_labels
from aiops_copilot.inputs.poll import (
    DynatracePoller,
    EmailPoller,
    KibanaAlertsPoller,
    OpenSearchAlertsPoller,
    ZabbixPoller,
)
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app


def hub(*cfgs: InputConfig) -> InputHub:
    return InputHub(list(cfgs))


def receive(h: InputHub, name: str, payload, headers=None, query=None):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return asyncio.run(h.receive(name, raw, headers or {}, query or {}))


# --- helpers -------------------------------------------------------------------------------------------


def test_path_tags_and_severity_helpers():
    doc = {"a": {"b": [{"c": 1}, {"c": 2}]}}
    assert get_path(doc, "$.a.b[1].c") == 2 and get_path(doc, "a.b.0.c") == 1 and get_path(doc, "$.x.y") is None
    assert tags_to_labels("env:prod, kube_namespace:shop") == {"env": "prod", "kube_namespace": "shop"}
    assert tags_to_labels([{"tag": "service", "value": "api"}]) == {"service": "api"}
    assert [normalize_severity(s) for s in ("P1", "Sev2", "Disaster", "low")] == ["critical", "warning", "critical",
                                                                                  "info"]


# --- push adapters -------------------------------------------------------------------------------------


def test_alertmanager_and_grafana_keep_the_webhook_shape():
    h = hub(InputConfig(name="alertmanager", kind="alertmanager"), InputConfig(name="grafana", kind="grafana"))
    item = {"status": "firing", "labels": {"alertname": "KubePodCrashLooping", "namespace": "shop",
                                           "pod": "api-7d9f8b6c5d-x2k4q", "severity": "warning"},
            "annotations": {"summary": "crash"}, "fingerprint": "f1", "startsAt": "2026-12-08T10:00:00Z"}
    [am] = receive(h, "alertmanager", {"alerts": [item]})
    assert am.fingerprint == "f1"  # unchanged, so older incidents still resolve after an upgrade
    assert am.labels["aiops_source"] == "alertmanager" and am.labels["namespace"] == "shop"
    [gr] = receive(h, "grafana", {"alerts": [{**item, "panelURL": "http://g/p", "valueString": "[ var='A' value=9 ]"}]})
    assert gr.labels["aiops_source_kind"] == "grafana" and gr.annotations["panelURL"] == "http://g/p"


PD_TRIGGERED = {"event": {"id": "E1", "event_type": "incident.triggered", "occurred_at": "2026-12-08T10:00:00Z",
                          "data": {"id": "Q1", "type": "incident", "title": "orders-api error rate", "number": 42,
                                   "urgency": "high", "service": {"summary": "orders-api"},
                                   "html_url": "https://acme.pagerduty.com/incidents/Q1"}}}


def test_pagerduty_signature_and_lifecycle(monkeypatch):
    monkeypatch.setenv("PD_SECRET", "s3cret")
    h = hub(InputConfig(name="pd", kind="pagerduty", signing_secret_env="PD_SECRET"))
    raw = json.dumps(PD_TRIGGERED).encode()
    with pytest.raises(InputError) as bad:
        receive(h, "pd", raw, {"X-PagerDuty-Signature": "v1=deadbeef"})
    assert bad.value.status == 401
    sig = "v1=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
    [a] = receive(h, "pd", raw, {"x-pagerduty-signature": f"v1=old,{sig}"})
    assert (a.name, a.status, a.labels["severity"], a.labels["service"]) == \
        ("orders-api error rate", "firing", "critical", "orders-api")
    resolved = json.loads(raw)
    resolved["event"]["event_type"] = "incident.resolved"
    raw2 = json.dumps(resolved).encode()
    sig2 = "v1=" + hmac.new(b"s3cret", raw2, hashlib.sha256).hexdigest()
    [r] = receive(h, "pd", raw2, {"X-PagerDuty-Signature": sig2})
    assert r.status == "resolved" and r.fingerprint == a.fingerprint
    ack = json.loads(raw)
    ack["event"]["event_type"] = "incident.acknowledged"
    raw3 = json.dumps(ack).encode()
    assert receive(h, "pd", raw3, {"X-PagerDuty-Signature": "v1=" + hmac.new(b"s3cret", raw3, hashlib.sha256)
                                   .hexdigest()}) == []


def test_opsgenie_create_and_close():
    h = hub(InputConfig(name="og", kind="opsgenie"))
    body = {"action": "Create", "alert": {"alertId": "a-1", "message": "Disk full on db-01", "priority": "P2",
                                          "tags": ["namespace:payments", "team:dba"], "entity": "db-01",
                                          "details": {"host": "db-01"}, "createdAt": 1765188000000}}
    [a] = receive(h, "og", body)
    assert (a.labels["namespace"], a.labels["host"], a.labels["severity"], a.labels["severity_raw"]) == \
        ("payments", "db-01", "critical", "P2")
    [c] = receive(h, "og", {**body, "action": "Close"})
    assert c.status == "resolved" and c.fingerprint == "opsgenie:a-1"
    assert receive(h, "og", {**body, "action": "AddNote"}) == []


def test_splunk_azure_gcp_cloudwatch():
    h = hub(InputConfig(name="splunk", kind="splunk"), InputConfig(name="azure", kind="azure_monitor"),
            InputConfig(name="gcp", kind="gcp_monitoring"), InputConfig(name="aws", kind="cloudwatch"))
    [s] = receive(h, "splunk", {"search_name": "5xx spike", "results_link": "https://splunk/x", "sid": "1",
                                "result": {"host": "web-01", "count": "120", "_raw": "GET / 500"}})
    assert s.labels["host"] == "web-01" and s.annotations["source_url"] == "https://splunk/x"
    az = {"schemaId": "azureMonitorCommonAlertSchema", "data": {"essentials": {
        "alertId": "/subscriptions/x/alerts/1", "alertRule": "High CPU", "severity": "Sev1",
        "monitorCondition": "Fired", "monitoringService": "Platform", "signalType": "Metric",
        "alertTargetIDs": ["/subscriptions/x/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm1"],
        "configurationItems": ["vm1"], "firedDateTime": "2026-12-08T10:00:00Z"},
        "alertContext": {"condition": {"allOf": [{"dimensions": [{"name": "namespace", "value": "shop"}]}]}}}}
    [a] = receive(h, "azure", az)
    assert (a.labels["host"], a.labels["severity"], a.labels["namespace"]) == ("vm1", "critical", "shop")
    az["data"]["essentials"]["monitorCondition"] = "Resolved"
    assert receive(h, "azure", az)[0].status == "resolved"
    g = {"version": "1.2", "incident": {"incident_id": "i1", "policy_name": "Pod restarts", "state": "open",
                                        "severity": "Warning", "summary": "restarts high", "url": "https://c/i1",
                                        "resource": {"type": "k8s_container", "labels": {
                                            "namespace_name": "shop", "pod_name": "api-1", "cluster_name": "c1"}}}}
    [gc] = receive(h, "gcp", g)
    assert (gc.labels["namespace"], gc.labels["pod"], gc.labels["severity"]) == ("shop", "api-1", "warning")
    alarm = {"AlarmName": "rds-cpu", "NewStateValue": "ALARM", "NewStateReason": "Threshold crossed",
             "Region": "eu-central-1", "Trigger": {"MetricName": "CPUUtilization", "Namespace": "AWS/RDS",
                                                   "Dimensions": [{"name": "DBInstanceIdentifier", "value": "orders"}]}}
    [cw] = receive(h, "aws", {"Type": "Notification", "Message": json.dumps(alarm)})
    assert (cw.status, cw.labels["database"], cw.labels["metric_namespace"]) == ("firing", "orders", "AWS/RDS")
    assert receive(h, "aws", {"Type": "Notification", "Message": json.dumps({**alarm, "NewStateValue": "OK"})}
                   )[0].status == "resolved"
    assert receive(h, "aws", {**alarm, "NewStateValue": "INSUFFICIENT_DATA"}) == []


@respx.mock
def test_sns_subscription_is_confirmed_only_on_aws_hosts():
    route = respx.get("https://sns.eu-central-1.amazonaws.com/confirm").mock(return_value=httpx.Response(200))
    h = hub(InputConfig(name="aws", kind="cloudwatch"))
    sub = {"Type": "SubscriptionConfirmation", "TopicArn": "arn:aws:sns:eu-central-1:1:t",
           "SubscribeURL": "https://sns.eu-central-1.amazonaws.com/confirm"}
    assert receive(h, "aws", sub, {"x-amz-sns-message-type": "SubscriptionConfirmation"})["status"] == "subscribed"
    assert route.called
    with pytest.raises(InputError):
        receive(h, "aws", {**sub, "SubscribeURL": "https://evil.example/confirm"},
                {"x-amz-sns-message-type": "SubscriptionConfirmation"})


def test_presets_for_user_written_payloads():
    h = hub(InputConfig(name="dd", kind="datadog"), InputConfig(name="dt", kind="dynatrace"),
            InputConfig(name="zbx", kind="zabbix"), InputConfig(name="kb", kind="elasticsearch"),
            InputConfig(name="os", kind="opensearch"))
    [d] = receive(h, "dd", {"title": "[Triggered] High latency", "transition": "Triggered", "priority": "P2",
                            "tags": "kube_namespace:shop,kube_deployment:api,env:prod", "cycle": "c1",
                            "host": "node-1", "alert_id": "123"})
    assert (d.labels["namespace"], d.labels["deployment"], d.labels["severity"]) == ("shop", "api", "critical")
    assert receive(h, "dd", {"title": "x", "transition": "Recovered", "cycle": "c1"})[0].status == "resolved"
    [t] = receive(h, "dt", {"ProblemID": "-123", "ProblemTitle": "Response time degradation", "State": "OPEN",
                            "ProblemSeverity": "PERFORMANCE", "Tags": "k8s.namespace.name:shop, team:core",
                            "ImpactedEntity": "orders-api"})
    assert (t.labels["namespace"], t.labels["severity"], t.labels["impacted_entity"]) == \
        ("shop", "warning", "orders-api")
    assert receive(h, "dt", {"ProblemID": "-123", "ProblemTitle": "x", "State": "RESOLVED"})[0].status == "resolved"
    [z] = receive(h, "zbx", {"event_id": "77", "value": "1", "name": "Free disk space is less than 10%",
                             "severity": "High", "host": "db-01",
                             "tags": json.dumps([{"tag": "namespace", "value": "payments"}])})
    assert (z.labels["host"], z.labels["severity"], z.labels["namespace"], z.status) == \
        ("db-01", "critical", "payments", "firing")
    assert receive(h, "zbx", {"event_id": "77", "value": "0", "name": "x"})[0].status == "resolved"
    [k] = receive(h, "kb", {"rule": "Error logs spike", "alert_id": "a1", "action_group": "threshold met",
                            "tags": "severity:critical,namespace:shop", "reason": "count > 100"})
    assert (k.labels["severity"], k.status) == ("critical", "firing")
    assert receive(h, "kb", {"rule": "x", "alert_id": "a1", "action_group": "recovered"})[0].status == "resolved"
    [o] = receive(h, "os", {"monitor": "5xx monitor", "trigger": "too many", "severity": "1", "state": "ACTIVE",
                            "alert_id": "o1"})
    assert o.labels["severity"] == "critical" and o.fingerprint == "os:o1"


def test_generic_mapping_with_items_constants_and_annotations():
    h = hub(InputConfig(name="custom", kind="generic", items="$.events",
                        mapping={"alertname": "$.title", "status": "$.state", "severity": "$.prio",
                                 "namespace": "$.ctx.ns", "team": "platform", "annotations.runbook": "$.doc",
                                 "id": "$.key"},
                        resolved_values=["cleared"], severity_map={"urgent": "critical"}))
    alerts = receive(h, "custom", {"events": [
        {"title": "Queue backlog", "state": "raised", "prio": "urgent", "ctx": {"ns": "jobs"}, "doc": "http://rb",
         "key": "k1"},
        {"title": "Queue backlog", "state": "cleared", "key": "k1"}]})
    assert [a.status for a in alerts] == ["firing", "resolved"]
    a = alerts[0]
    assert (a.labels["severity"], a.labels["namespace"], a.labels["team"], a.annotations["runbook"]) == \
        ("critical", "jobs", "platform", "http://rb")
    assert alerts[0].fingerprint == alerts[1].fingerprint == "custom:k1"
    with pytest.raises(InputError) as e:
        receive(h, "custom", {"events": [{"state": "x"}]})
    assert e.value.status == 400


def test_loop_guard_filters_and_unknown_input():
    h = hub(InputConfig(name="g", kind="generic", severities=["critical"], exclude_namespaces=["kube-system"]))
    assert receive(h, "g", {"alertname": "ours", "aiops_copilot": "inc-1"}) == []
    assert receive(h, "g", {"alertname": "low", "severity": "info"}) == []
    assert receive(h, "g", {"alertname": "sys", "severity": "critical", "namespace": "kube-system"}) == []
    assert len(receive(h, "g", {"alertname": "real", "severity": "critical"})) == 1
    with pytest.raises(InputError) as e:
        receive(h, "nope", {})
    assert e.value.status == 404


def test_config_rejects_bad_inputs_and_keeps_old_alert_source():
    with pytest.raises(ValueError):
        InputConfig(name="Bad Name", kind="generic")
    with pytest.raises(ValueError):
        InputConfig(name="x", kind="nagios")
    with pytest.raises(ValueError):
        Settings(inputs=[{"name": "a", "kind": "generic"}, {"name": "a", "kind": "grafana"}])
    old = Settings(alert_source={"mode": "poll", "alertmanager_url": "http://am:9093", "namespaces": ["shop"]})
    [inp] = old.effective_inputs()
    assert (inp.name, inp.kind, inp.mode, inp.url, inp.namespaces) == \
        ("alertmanager", "alertmanager", "poll", "http://am:9093", ["shop"])


# --- pollers -------------------------------------------------------------------------------------------


@respx.mock
def test_zabbix_poller_reports_new_and_gone(monkeypatch):
    monkeypatch.setenv("ZBX_TOKEN", "t")
    cfg = InputConfig(name="zbx", kind="zabbix", mode="poll", url="https://zabbix.example",
                      auth={"token_env": "ZBX_TOKEN"})
    problems = [{"eventid": "1", "name": "CPU high", "severity": "4", "clock": "1765188000",
                 "tags": [{"tag": "service", "value": "api"}]}]

    def answer(request):
        body = json.loads(request.content)
        if body["method"] == "problem.get":
            return httpx.Response(200, json={"result": problems})
        return httpx.Response(200, json={"result": [{"eventid": "1", "hosts": [{"host": "app-01"}]}]})

    route = respx.post("https://zabbix.example/api_jsonrpc.php").mock(side_effect=answer)
    p = ZabbixPoller(cfg)
    new, gone = asyncio.run(p.poll_once())
    assert [(a.name, a.labels["host"], a.labels["severity"]) for a in new] == [("CPU high", "app-01", "critical")]
    assert route.calls[0].request.headers["authorization"] == "Bearer t"
    problems.clear()
    new, gone = asyncio.run(p.poll_once())
    assert new == [] and [a.status for a in gone] == ["resolved"]


@respx.mock
def test_dynatrace_kibana_opensearch_pollers(monkeypatch):
    monkeypatch.setenv("DT_TOKEN", "dt0c01.abc")
    route = respx.get("https://abc.live.dynatrace.com/api/v2/problems").mock(return_value=httpx.Response(200, json={
        "problems": [{"problemId": "P-1", "displayId": "P-25", "title": "Failure rate increase",
                      "severityLevel": "ERROR", "startTime": 1765188000000,
                      "impactedEntities": [{"name": "orders-api"}],
                      "entityTags": [{"key": "k8s.namespace.name", "value": "shop"}]}]}))
    [d], _ = asyncio.run(DynatracePoller(InputConfig(
        name="dt", kind="dynatrace", mode="poll", url="https://abc.live.dynatrace.com",
        auth={"token_env": "DT_TOKEN"})).poll_once())
    assert (d.labels["namespace"], d.labels["severity"]) == ("shop", "critical")
    assert route.calls[0].request.headers["authorization"] == "Api-Token dt0c01.abc"
    respx.post("https://es.example/.alerts-*/_search").mock(return_value=httpx.Response(200, json={
        "hits": {"hits": [{"_id": "x", "_source": {"kibana.alert.rule.name": "Errors", "kibana.alert.uuid": "u1",
                                                   "kibana.alert.severity": "high", "host.name": "web-1",
                                                   "kibana.alert.reason": "count > 5"}}]}}))
    [k], _ = asyncio.run(KibanaAlertsPoller(InputConfig(name="kb", kind="elasticsearch", mode="poll",
                                                        url="https://es.example")).poll_once())
    assert (k.name, k.labels["host"], k.labels["severity"]) == ("Errors", "web-1", "critical")
    respx.get("https://os.example/_plugins/_alerting/monitors/alerts").mock(return_value=httpx.Response(200, json={
        "alerts": [{"id": "o1", "monitor_name": "5xx", "trigger_name": "t", "severity": "3", "state": "ACTIVE"}]}))
    [o], _ = asyncio.run(OpenSearchAlertsPoller(InputConfig(name="os", kind="opensearch", mode="poll",
                                                            url="https://os.example")).poll_once())
    assert o.labels["severity"] == "warning"


def test_email_rules_turn_mail_into_alerts():
    cfg = InputConfig(name="mail", kind="email", imap=ImapConfig(host="mail.example", username="u"), rules=[
        EmailRule(subject=r"^\[(?P<severity>\w+)\] (?P<alertname>.+) on (?P<host>\S+)$",
                  resolved_subject=r"^\[RECOVERY\] (?P<alertname>.+) on (?P<host>\S+)$",
                  body=r"namespace=(?P<namespace>\S+)", labels={"team": "ops"})])
    p = EmailPoller(cfg)

    def mail(subject: str, body: str) -> EmailMessage:
        m = EmailMessage()
        m["Subject"], m["From"] = subject, "nagios@example"
        m.set_content(body)
        return m

    a = p.parse_message(mail("[CRITICAL] Disk full on db-01", "details: namespace=payments"))
    assert (a.name, a.labels["host"], a.labels["severity"], a.labels["namespace"], a.labels["team"]) == \
        ("Disk full", "db-01", "critical", "payments", "ops")
    r = p.parse_message(mail("[RECOVERY] Disk full on db-01", "ok"))
    assert r.status == "resolved" and r.fingerprint == a.fingerprint
    assert p.parse_message(mail("Weekly report", "hello")) is None


# --- through the server --------------------------------------------------------------------------------


def server(settings, monkeypatch) -> TestClient:
    monkeypatch.setenv("GEN_TOKEN", "abc")
    settings.inputs = [InputConfig(name="alertmanager", kind="alertmanager"),
                       InputConfig(name="custom", kind="generic", token_env="GEN_TOKEN")]
    return TestClient(create_app(Pipeline(settings, [], None)))


def test_server_routes_each_input_and_checks_its_token(settings, monkeypatch):
    with server(settings, monkeypatch) as c:
        assert c.post("/webhook/custom", json={"alertname": "x"}).status_code == 401
        r = c.post("/webhook/custom?token=abc", json={"alertname": "Queue backlog", "namespace": "jobs"})
        assert r.status_code == 202 and r.json() == {"input": "custom", "accepted": ["Queue backlog"],
                                                    "grouped": [], "skipped": []}
        r = c.post("/webhook/custom", json={"nothing": 1}, headers={"Authorization": "Bearer abc"})
        assert r.status_code == 400
        assert c.post("/webhook/missing", json={}).status_code == 404
        assert c.post("/webhook/alertmanager", content=b"not json").status_code == 400
        inputs = {i["name"]: i for i in c.get("/api/inputs").json()}
        assert inputs["custom"]["received"] == 1 and inputs["custom"]["path"] == "/webhook/custom"
        rows = c.get("/api/alerts").json()
        assert rows[0]["labels"]["aiops_source"] == "custom"
