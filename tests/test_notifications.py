"""Notification channels: routing, filters, each tool's payload, failure handling, server events."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from aiops_copilot.config import NotificationConfig, Settings
from aiops_copilot.inputs import InputHub
from aiops_copilot.inputs.base import LOOP_LABEL
from aiops_copilot.models import ActionRecord, Alert, Category, Incident, RCAResult, Remediation, Target
from aiops_copilot.notify import NotificationHub, render
from aiops_copilot.notify.channels import EmailChannel
from aiops_copilot.notify.message import fill


def incident(severity="critical", ns="shop", source="alertmanager", confidence=0.9, **extra) -> Incident:
    return Incident(
        id="20261208-100000-abc123",
        alert=Alert(labels={"alertname": "KubePodCrashLooping", "severity": severity, "namespace": ns,
                            "aiops_source": source}),
        target=Target(namespace=ns, workload="checkout-api"),
        analysis=RCAResult(category=Category.OOM, root_cause="OOMKilled at the 64Mi limit", confidence=confidence,
                           evidence=["exit code 137", "memory at limit"],
                           remediation=Remediation(kind="gitops_patch", description="raise memory to 256Mi")),
        actions=[ActionRecord(kind="pull_request", status="opened", url="https://github.com/o/r/pull/1")],
        **extra,
    )


def cfg(**kw) -> NotificationConfig:
    return NotificationConfig(**{"name": "ch", **kw})


def hub(*channels: NotificationConfig) -> NotificationHub:
    return NotificationHub(list(channels), ui_url="https://aiops.example.com")


def run(coro):
    return asyncio.run(coro)


def test_message_and_template():
    msg = render("incident.opened", incident(), "https://aiops.example.com/")
    assert msg.title == "KubePodCrashLooping · shop/checkout-api"
    assert "OOMKilled" in msg.text and "Pull request opened: https://github.com/o/r/pull/1" in msg.text
    assert msg.url == "https://aiops.example.com/ui/#/incident/20261208-100000-abc123"
    assert msg.dedup_key == "aiops-copilot:20261208-100000-abc123" and msg.severity == "critical"
    assert render("incident.resolved", incident(), None).status == "resolved"
    body = fill({"t": "{{ title }}!", "ev": "{{ incident.analysis.evidence }}", "n": 3, "x": "{{ missing.path }}"},
                msg.context)
    assert body == {"t": f"{msg.title}!", "ev": ["exit code 137", "memory at limit"], "n": 3, "x": None}


def test_config_defaults_and_validation():
    with pytest.raises(ValueError):
        NotificationConfig(name="x", kind="carrier-pigeon")
    with pytest.raises(ValueError):
        NotificationConfig(name="x", kind="slack", events=["incident.exploded"])
    assert NotificationConfig(name="x", kind="slack", events=["*"]).events[-1] == "verification.failed"
    with pytest.raises(ValueError):
        Settings(notifications=[{"name": "a", "kind": "slack"}, {"name": "a", "kind": "teams"}])
    legacy = Settings(notify={"webhook_url": "https://hooks.slack.com/x"}).effective_notifications()
    assert [(c.name, c.kind, c.events) for c in legacy] == [("default", "slack", ["incident.opened"])]
    assert Settings().effective_notifications() == []
    h = hub(cfg(kind="pagerduty", token_env="PD"), cfg(name="chat", kind="slack", url="https://h"))
    assert h.channels[0].events == ["incident.opened", "incident.resolved"]
    assert "action.awaiting_approval" in h.channels[1].events


def test_filters():
    h = hub(cfg(kind="slack", url="https://h", severities=["critical"], namespaces=["shop"], sources=["grafana"],
                categories=["oom"], min_confidence=0.5))
    ch = h.channels[0]
    assert h.wants(ch, "incident.opened", incident(source="grafana"))
    assert not h.wants(ch, "incident.opened", incident(source="alertmanager"))
    assert not h.wants(ch, "incident.opened", incident(source="grafana", severity="warning"))
    assert not h.wants(ch, "incident.opened", incident(source="grafana", ns="other"))
    assert not h.wants(ch, "incident.opened", incident(source="grafana", confidence=0.3))
    assert h.wants(ch, "incident.resolved", incident(source="grafana", confidence=0.3))
    assert not h.wants(ch, "verification.worked", incident(source="grafana"))  # not in the default events


def test_no_channel_logs_only():
    records = run(hub().publish("incident.opened", incident()))
    assert [r.status for r in records] == ["logged"]
    assert run(hub().publish("incident.resolved", incident())) == []


@respx.mock
def test_slack_webhook_and_bot(monkeypatch):
    hook = respx.post("https://hooks.slack.com/services/T/B/x").mock(return_value=httpx.Response(200, text="ok"))
    bot = respx.post("https://slack.com/api/chat.postMessage").mock(
        return_value=httpx.Response(200, json={"ok": True}))
    monkeypatch.setenv("SLACK_URL", "https://hooks.slack.com/services/T/B/x")
    monkeypatch.setenv("SLACK_BOT", "xoxb-1")
    h = hub(cfg(name="hook", kind="slack", url_env="SLACK_URL"),
            cfg(name="bot", kind="slack", token_env="SLACK_BOT", channel="#ops"))
    records = run(h.publish("incident.opened", incident()))
    assert [r.status for r in records] == ["sent", "sent"]
    body = json.loads(hook.calls[0].request.content)
    assert "KubePodCrashLooping" in body["text"] and body["blocks"][-1]["elements"][0]["url"].endswith("abc123")
    assert json.loads(bot.calls[0].request.content)["channel"] == "#ops"
    assert bot.calls[0].request.headers["authorization"] == "Bearer xoxb-1"


@respx.mock
def test_teams_adaptive_card():
    route = respx.post("https://prod.westeurope.logic.azure.com/workflows/1").mock(return_value=httpx.Response(202))
    run(hub(cfg(kind="teams", url="https://prod.westeurope.logic.azure.com/workflows/1"))
        .publish("incident.opened", incident()))
    body = json.loads(route.calls[0].request.content)
    card = body["attachments"][0]["content"]
    assert body["type"] == "message" and card["type"] == "AdaptiveCard"
    assert card["body"][0]["color"] == "attention" and card["actions"][0]["type"] == "Action.OpenUrl"


@respx.mock
def test_pagerduty_trigger_and_resolve(monkeypatch):
    monkeypatch.setenv("PD_KEY", "R0UTING")
    route = respx.post("https://events.pagerduty.com/v2/enqueue").mock(return_value=httpx.Response(202))
    h = hub(cfg(kind="pagerduty", token_env="PD_KEY"))
    run(h.publish("incident.opened", incident()))
    run(h.publish("incident.resolved", incident()))
    trig, res = (json.loads(c.request.content) for c in route.calls)
    assert trig["event_action"] == "trigger" and trig["routing_key"] == "R0UTING"
    assert trig["payload"]["severity"] == "critical" and trig["payload"]["group"] == "shop"
    assert trig["payload"]["custom_details"][LOOP_LABEL] == "true"
    assert res == {"routing_key": "R0UTING", "event_action": "resolve", "dedup_key": trig["dedup_key"]}


@respx.mock
def test_opsgenie_and_jsm(monkeypatch):
    monkeypatch.setenv("OG", "k")
    create = respx.post("https://api.eu.opsgenie.com/v2/alerts").mock(return_value=httpx.Response(202))
    close = respx.post(url__regex=r"https://api\.eu\.opsgenie\.com/v2/alerts/.+/close").mock(
        return_value=httpx.Response(202))
    jsm = respx.post("https://api.atlassian.com/jsm/ops/api/cloud-1/v1/alerts").mock(return_value=httpx.Response(202))
    lookup = respx.get("https://api.atlassian.com/jsm/ops/api/cloud-1/v1/alerts").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "a-1"}]}))
    jsm_close = respx.post("https://api.atlassian.com/jsm/ops/api/cloud-1/v1/alerts/a-1/close").mock(
        return_value=httpx.Response(202))
    h = hub(cfg(kind="opsgenie", token_env="OG", url="https://api.eu.opsgenie.com"),
            cfg(name="jsm", kind="opsgenie", token_env="OG", url="https://api.atlassian.com/jsm/ops/api/cloud-1",
                auth={"username": "ops@example.com"}))
    run(h.publish("incident.opened", incident()))
    run(h.publish("incident.resolved", incident()))
    body = json.loads(create.calls[0].request.content)
    assert body["priority"] == "P1" and LOOP_LABEL in body["tags"] and "namespace:shop" in body["tags"]
    assert create.calls[0].request.headers["authorization"] == "GenieKey k"
    assert close.calls[0].request.url.params["identifierType"] == "alias"
    assert jsm.calls[0].request.headers["authorization"].startswith("Basic ")
    assert "alias" in lookup.calls[0].request.url.params["query"] and jsm_close.called


@respx.mock
def test_grafana_irm_and_webhook_template(monkeypatch):
    monkeypatch.setenv("IRM_URL", "https://oncall.example.grafana.net/integrations/v1/formatted_webhook/abc/")
    irm = respx.post("https://oncall.example.grafana.net/integrations/v1/formatted_webhook/abc/").mock(
        return_value=httpx.Response(200))
    hook = respx.post("https://hooks.example.com/aiops").mock(return_value=httpx.Response(200))
    templ = respx.post("https://hooks.example.com/custom").mock(return_value=httpx.Response(200))
    monkeypatch.setenv("HOOK_TOKEN", "t0k")
    h = hub(cfg(kind="grafana_irm", url_env="IRM_URL"),
            cfg(name="hook", kind="webhook", url="https://hooks.example.com/aiops", auth={"token_env": "HOOK_TOKEN"}),
            cfg(name="custom", kind="webhook", url="https://hooks.example.com/custom",
                template={"summary": "{{ title }}", "sev": "{{ severity }}", "id": "{{ incident.id }}"}))
    run(h.publish("incident.opened", incident()))
    run(h.publish("incident.resolved", incident()))
    first, second = (json.loads(c.request.content) for c in irm.calls)
    assert first["state"] == "alerting" and second["state"] == "ok" and first["alert_uid"] == second["alert_uid"]
    body = json.loads(hook.calls[0].request.content)
    assert body[LOOP_LABEL] == "true" and body["namespace"] == "shop" and body["event"] == "incident.opened"
    assert hook.calls[0].request.headers["authorization"] == "Bearer t0k"
    assert json.loads(templ.calls[0].request.content) == {
        "summary": "KubePodCrashLooping · shop/checkout-api", "sev": "critical", "id": "20261208-100000-abc123"}


@respx.mock
def test_failures_are_recorded_not_raised(monkeypatch):
    respx.post("https://hooks.example.com/down").mock(return_value=httpx.Response(500, text="boom"))
    h = hub(cfg(name="down", kind="webhook", url="https://hooks.example.com/down"),
            cfg(name="nokey", kind="pagerduty", token_env="PD_MISSING"))
    records = run(h.publish("incident.opened", incident()))
    assert [r.status for r in records] == ["failed", "failed"]
    assert "HTTP 500" in records[0].detail and "PD_MISSING" in records[1].detail
    state = {s["name"]: s for s in h.summary()}
    assert state["down"]["failed"] == 1 and state["down"]["last_error"].startswith("incident.opened")


def test_email_message():
    ch = EmailChannel(cfg(kind="email", smtp={"from": "aiops@example.com", "to": ["ops@example.com"]}),
                      httpx.AsyncClient())
    m = ch.build(render("incident.opened", incident(), None))
    assert m["Subject"] == "[AIOps critical] KubePodCrashLooping · shop/checkout-api"
    assert m["To"] == "ops@example.com" and m["X-AIOps-Copilot"] == "true"
    assert "OOMKilled" in m.get_content()


def test_own_notification_coming_back_is_dropped():
    """The default webhook body posted to a generic input is ignored by the loop guard."""
    msg = render("incident.opened", incident(), None)
    body = hub(cfg(kind="webhook", url="https://x")).channels[0].payload(msg)
    inputs = InputHub(Settings(inputs=[{"name": "generic", "kind": "generic"}]).inputs)
    got = run(inputs.receive("generic", json.dumps(body).encode(), {}, {}, None))
    assert got == []


@respx.mock
def test_server_publishes_resolved_and_test(settings, runbooks):
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.server import create_app
    from aiops_copilot.store import Store

    route = respx.post("https://hooks.example.com/aiops").mock(return_value=httpx.Response(200))
    pipe = Pipeline(settings, [], runbooks,
                    notifier=hub(cfg(name="hook", kind="webhook", url="https://hooks.example.com/aiops")))
    store = Store(":memory:")
    store.save_incident(incident())
    client = TestClient(create_app(pipe, store=store))
    with client:
        r = client.post("/api/incidents/20261208-100000-abc123/status", json={"status": "resolved"})
        assert r.status_code == 200
        for _ in range(50):
            if route.calls:
                break
            time.sleep(0.02)
        assert json.loads(route.calls[0].request.content)["event"] == "incident.resolved"
        # Resolving again does not notify twice.
        client.post("/api/incidents/20261208-100000-abc123/status", json={"status": "resolved"})
        time.sleep(0.1)
        assert len(route.calls) == 1
        t = client.post("/api/notifications/hook/test").json()
        assert t["status"] == "sent" and json.loads(route.calls[1].request.content)["event"] == "test"
        assert client.post("/api/notifications/nope/test").status_code == 404
        assert client.get("/api/notifications").json()[0]["sent"] == 2


@respx.mock
def test_pipeline_notifies_with_audit(settings, runbooks):
    from aiops_copilot.audit import AuditLog
    from aiops_copilot.collectors import FixtureCollector
    from aiops_copilot.models import IncidentContext
    from aiops_copilot.pipeline import Pipeline

    route = respx.post("https://hooks.example.com/aiops").mock(return_value=httpx.Response(200))
    audit = AuditLog(settings.audit_path)
    pipe = Pipeline(settings, [FixtureCollector(IncidentContext(), "api")], runbooks, audit=audit,
                    notifier=hub(cfg(name="hook", kind="webhook", url="https://hooks.example.com/aiops")))
    inc = run(pipe.run(Alert(labels={"alertname": "KubePodCrashLooping", "namespace": "demo",
                                     "pod": "api-7d9f8b6c5d-00001"})))
    assert route.called and json.loads(route.calls[0].request.content)["event"] == "incident.opened"
    assert any(a.kind == "notify" and a.status == "sent" for a in inc.actions)
    assert any(e["event"] == "notify" and e["data"].get("on") == "incident.opened" for e in audit.events(inc.id))


# --- buttons (docs/notifications.md#buttons) ---

def test_interactive_slack_needs_a_signing_secret():
    with pytest.raises(ValueError):
        cfg(kind="slack", url_env="X", interactive=True)
    assert cfg(kind="teams", url="https://x", interactive=True).interactive


@respx.mock
def test_slack_and_teams_buttons():
    hook = respx.post("https://hooks.slack.com/services/T/B/x").mock(return_value=httpx.Response(200, text="ok"))
    teams = respx.post("https://teams.example/wf").mock(return_value=httpx.Response(202))
    h = hub(cfg(name="s", kind="slack", url="https://hooks.slack.com/services/T/B/x", interactive=True,
                signing_secret_env="SLACK_SIGNING"),
            cfg(name="t", kind="teams", url="https://teams.example/wf", interactive=True))
    run(h.publish("incident.opened", incident()))
    actions = json.loads(hook.calls[0].request.content)["blocks"][-1]["elements"]
    assert [a["action_id"] for a in actions] == ["aiops_rate_correct", "aiops_rate_partial", "aiops_rate_wrong",
                                                 "aiops_applied", "aiops_open"]
    assert actions[0]["value"] == "20261208-100000-abc123"
    card = json.loads(teams.calls[0].request.content)["attachments"][0]["content"]
    urls = [a["url"] for a in card["actions"]]
    assert urls[1].endswith("abc123?do=rate") and urls[2].endswith("abc123?do=applied")
    # A resolved incident can still be rated, but "fix applied" is gone.
    run(h.publish("incident.resolved", incident()))
    ids = [a.get("action_id") for a in json.loads(hook.calls[1].request.content)["blocks"][-1]["elements"]]
    assert "aiops_rate_wrong" in ids and "aiops_applied" not in ids


def _slack_post(client, secret, payload, ts=None, sig=None):
    import hashlib
    import hmac
    from urllib.parse import urlencode

    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = ts or str(int(time.time()))
    good = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    return client.post("/slack/interactions", content=body, headers={
        "content-type": "application/x-www-form-urlencoded", "x-slack-request-timestamp": ts,
        "x-slack-signature": sig or good})


@respx.mock
def test_slack_clicks_rate_and_start_verification(settings, runbooks, monkeypatch):
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.server import create_app
    from aiops_copilot.store import Store
    from aiops_copilot.verify import Verifier

    monkeypatch.setenv("SLACK_SIGNING", "s3cret")
    reply = respx.post("https://hooks.slack.com/actions/T/1/x").mock(return_value=httpx.Response(200))
    ch = cfg(name="s", kind="slack", url="https://hooks.slack.com/services/T/B/x", interactive=True,
             signing_secret_env="SLACK_SIGNING")
    s = settings.model_copy(update={"notifications": [ch]})
    pipe = Pipeline(s, [], runbooks)
    store = Store(":memory:")
    store.save_incident(incident())
    client = TestClient(create_app(pipe, store=store, verifier=Verifier(s.verification, store)))
    iid = "20261208-100000-abc123"
    click = {"type": "block_actions", "user": {"id": "U1", "username": "ayse"},
             "response_url": "https://hooks.slack.com/actions/T/1/x",
             "actions": [{"action_id": "aiops_rate_wrong", "value": iid}, {"action_id": "aiops_applied", "value": iid}]}
    with client:
        assert _slack_post(client, "wrong-secret", click).status_code == 401
        assert _slack_post(client, "s3cret", click, ts=str(int(time.time()) - 600)).status_code == 401
        r = _slack_post(client, "s3cret", click)
        assert r.status_code == 200 and len(r.json()["done"]) == 2
        for _ in range(50):
            if reply.calls:
                break
            time.sleep(0.02)
    assert store.feedback(iid)[0]["root_cause"] == "wrong" and store.feedback(iid)[0]["author"] == "slack:ayse"
    v = store.get_incident(iid).verification
    assert v["status"] == "watching" and v["applied_by"] == "slack:ayse" and v["source"] == "slack"
    assert json.loads(reply.calls[0].request.content)["response_type"] == "ephemeral"


# --- tickets (docs/notifications.md#jira-and-servicenow) ---

def test_ticket_config_validation():
    with pytest.raises(ValueError):
        cfg(kind="jira", url="https://acme.atlassian.net")  # no project
    with pytest.raises(ValueError):
        cfg(kind="servicenow")  # no url
    assert cfg(kind="jira", url="https://j", ticket={"project": "OPS"}).ticket.issue_type == "Task"


@respx.mock
def test_jira_creates_comments_and_closes(monkeypatch):
    monkeypatch.setenv("JIRA_TOKEN", "t")
    base = "https://acme.atlassian.net"
    open_issues: list[dict] = []
    search = respx.post(f"{base}/rest/api/2/search/jql").mock(
        side_effect=lambda req: httpx.Response(200, json={"issues": list(open_issues)}))
    create = respx.post(f"{base}/rest/api/2/issue").mock(return_value=httpx.Response(201, json={"key": "OPS-7"}))
    comment = respx.post(f"{base}/rest/api/2/issue/OPS-7/comment").mock(return_value=httpx.Response(201))
    trans = respx.get(f"{base}/rest/api/2/issue/OPS-7/transitions").mock(return_value=httpx.Response(
        200, json={"transitions": [{"id": "31", "name": "Done"}]}))
    do = respx.post(f"{base}/rest/api/2/issue/OPS-7/transitions").mock(return_value=httpx.Response(204))
    h = hub(cfg(kind="jira", url=base, auth={"username": "ops@acme.io", "password_env": "JIRA_TOKEN"},
                ticket={"project": "OPS", "resolve_transition": "done", "fields": {"priority": {"name": "High"}}}))
    assert [r.status for r in run(h.publish("incident.opened", incident()))] == ["sent"]
    fields = json.loads(create.calls[0].request.content)["fields"]
    assert fields["project"] == {"key": "OPS"} and fields["priority"] == {"name": "High"}
    assert "aiops-20261208-100000-abc123" in fields["labels"] and "aiops-copilot" in fields["labels"]
    assert 'labels = "aiops-20261208-100000-abc123"' in json.loads(search.calls[0].request.content)["jql"]
    assert create.calls[0].request.headers["authorization"].startswith("Basic ")
    open_issues.append({"key": "OPS-7"})
    run(h.publish("incident.opened", incident()))  # a second analysis of the same group: comment, no new issue
    assert create.call_count == 1 and comment.call_count == 1
    run(h.publish("incident.resolved", incident()))
    assert comment.call_count == 2 and trans.called
    assert json.loads(do.calls[0].request.content) == {"transition": {"id": "31"}}


@respx.mock
def test_jira_data_center_falls_back_to_search():
    base = "https://jira.acme.local"
    respx.post(f"{base}/rest/api/2/search/jql").mock(return_value=httpx.Response(404))
    old = respx.post(f"{base}/rest/api/2/search").mock(return_value=httpx.Response(200, json={"issues": []}))
    respx.post(f"{base}/rest/api/2/issue").mock(return_value=httpx.Response(201, json={"key": "OPS-1"}))
    assert [r.status for r in run(hub(cfg(kind="jira", url=base, ticket={"project": "OPS"}))
                                  .publish("incident.opened", incident()))] == ["sent"]
    assert old.called


@respx.mock
def test_servicenow_creates_notes_and_resolves(monkeypatch):
    monkeypatch.setenv("SN_PW", "pw")
    base = "https://acme.service-now.com"
    rows: list[dict] = []
    query = respx.get(f"{base}/api/now/table/incident").mock(
        side_effect=lambda req: httpx.Response(200, json={"result": list(rows)}))
    create = respx.post(f"{base}/api/now/table/incident").mock(return_value=httpx.Response(201, json={}))
    patch = respx.patch(f"{base}/api/now/table/incident/abc").mock(return_value=httpx.Response(200, json={}))
    h = hub(cfg(kind="servicenow", url=base, auth={"username": "aiops", "password_env": "SN_PW"},
                ticket={"fields": {"assignment_group": "Platform Ops"}}))
    run(h.publish("incident.opened", incident()))
    body = json.loads(create.calls[0].request.content)
    assert body["correlation_id"] == "aiops-copilot:20261208-100000-abc123" and body["urgency"] == "1"
    assert body["assignment_group"] == "Platform Ops"
    q = query.calls[0].request.url.params["sysparm_query"]
    assert q == "correlation_id=aiops-copilot:20261208-100000-abc123^active=true"
    rows.append({"sys_id": "abc", "number": "INC0010001"})
    run(h.publish("action.failed", incident(), action=ActionRecord(kind="argocd-sync", status="failed")))
    assert "work_notes" in json.loads(patch.calls[0].request.content)
    run(h.publish("incident.resolved", incident()))
    closed = json.loads(patch.calls[1].request.content)
    assert closed["state"] == "6" and closed["close_code"] == "Solution provided" and closed["close_notes"]
    assert create.call_count == 1
