"""The notification channels. Each turns a Message into its tool's API call and raises on failure."""

from __future__ import annotations

import asyncio
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from typing import Any

import httpx

from ..config import NOTIFY_EVENTS, NotificationConfig
from ..httpclient import build_client
from ..inputs.base import LOOP_LABEL
from .message import Message, fill


class NotificationError(Exception):
    pass


def _env(name: str | None, what: str) -> str:
    if not name:
        raise NotificationError(f"{what} is not configured")
    value = os.environ.get(name)
    if not value:
        raise NotificationError(f"{what}: environment variable {name} is not set")
    return value


def _check(resp: httpx.Response) -> httpx.Response:
    if resp.status_code >= 400:
        raise NotificationError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    return resp


class Channel:
    # Events a channel gets when its config does not list any.
    DEFAULT_EVENTS = ["incident.opened", "incident.resolved", "action.awaiting_approval", "action.failed",
                      "verification.failed"]

    def __init__(self, cfg: NotificationConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client

    @property
    def events(self) -> list[str]:
        return self.cfg.events if "events" in self.cfg.model_fields_set else self.DEFAULT_EVENTS

    def endpoint(self, default: str | None = None) -> str:
        if self.cfg.url_env:
            return _env(self.cfg.url_env, f"{self.cfg.name} URL")
        if self.cfg.url:
            return self.cfg.url
        if default:
            return default
        raise NotificationError(f"{self.cfg.name}: set url or url_env")

    def secrets(self) -> list[str]:
        """Environment variables the channel needs (doctor)."""
        return [e for e in (self.cfg.url_env, self.cfg.token_env) if e]

    async def send(self, msg: Message) -> None:
        raise NotImplementedError


# Events whose message carries buttons when the channel is interactive: rating needs an analysis, "fix applied"
# makes sense until the fix has been applied.
RATE_EVENTS = {"incident.opened", "incident.resolved", "verification.worked", "verification.failed"}
APPLIED_EVENTS = {"incident.opened", "action.succeeded"}
# Slack action_id -> what the button does (server.py /slack/interactions).
SLACK_ACTIONS = {"aiops_rate_correct": ("rate", "correct"), "aiops_rate_partial": ("rate", "partial"),
                 "aiops_rate_wrong": ("rate", "wrong"), "aiops_applied": ("applied", None)}


def _plain(msg: Message) -> str:
    out = [msg.text]
    out.append(" · ".join(f"{k}: {v}" for k, v in msg.facts))
    if msg.url:
        out.append(msg.url)
    return "\n".join(x for x in out if x)


class SlackChannel(Channel):
    """Incoming webhook (url / url_env) or a bot token (token_env + channel, chat.postMessage)."""

    def payload(self, msg: Message) -> dict[str, Any]:
        icon = {"critical": ":red_circle:", "warning": ":large_orange_circle:", "info": ":large_blue_circle:"}
        head = ":white_check_mark:" if msg.resolved else icon.get(msg.severity, "")
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"{head} *{msg.title}*\n{msg.text}"[:3000]}},
            {"type": "context", "elements": [
                {"type": "mrkdwn", "text": " · ".join(f"{k}: {v}" for k, v in msg.facts)}]},
        ]
        buttons: list[dict[str, Any]] = []
        if self.cfg.interactive and msg.incident_id:
            def button(action_id: str, text: str, style: str | None = None) -> dict[str, Any]:
                b = {"type": "button", "action_id": action_id, "value": msg.incident_id,
                     "text": {"type": "plain_text", "text": text}}
                return b | ({"style": style} if style else {})

            if msg.event in RATE_EVENTS:
                buttons += [button("aiops_rate_correct", "Root cause correct", "primary"),
                            button("aiops_rate_partial", "Partly"), button("aiops_rate_wrong", "Wrong", "danger")]
            if msg.event in APPLIED_EVENTS:
                buttons.append(button("aiops_applied", "Fix applied"))
        if msg.url:
            buttons.append({"type": "button", "action_id": "aiops_open", "text": {"type": "plain_text",
                            "text": "Open in AIOps Copilot"}, "url": msg.url})
        if buttons:
            blocks.append({"type": "actions", "block_id": "aiops", "elements": buttons})
        return {"text": f"{msg.title}\n{_plain(msg)}", "blocks": blocks}

    def secrets(self) -> list[str]:
        return [*super().secrets(), *([self.cfg.signing_secret_env] if self.cfg.signing_secret_env else [])]

    async def send(self, msg: Message) -> None:
        body = self.payload(msg)
        if self.cfg.token_env:
            if not self.cfg.channel:
                raise NotificationError(f"{self.cfg.name}: a bot token needs `channel`")
            token = _env(self.cfg.token_env, "slack bot token")
            resp = _check(await self.client.post(self.endpoint("https://slack.com/api/chat.postMessage"),
                                                 json={"channel": self.cfg.channel, **body},
                                                 headers={"Authorization": f"Bearer {token}"}))
            data = resp.json()
            if not data.get("ok"):
                raise NotificationError(f"slack: {data.get('error', 'not ok')}")
            return
        _check(await self.client.post(self.endpoint(), json=body))


class TeamsChannel(Channel):
    """A Teams Workflows webhook ("Post to a channel when a webhook request is received") with an Adaptive
    Card. Office 365 connectors (the old incoming webhooks) were retired; use a Workflows URL."""

    def payload(self, msg: Message) -> dict[str, Any]:
        color = "good" if msg.resolved else {"critical": "attention", "warning": "warning"}.get(msg.severity,
                                                                                                "accent")
        card: dict[str, Any] = {
            "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4",
            "body": [
                {"type": "TextBlock", "text": msg.title, "weight": "bolder", "size": "medium", "wrap": True,
                 "color": color},
                {"type": "TextBlock", "text": msg.text.replace("\n", "\n\n"), "wrap": True},
                {"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in msg.facts]},
            ],
        }
        if msg.url:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "Open in AIOps Copilot", "url": msg.url}]
            # A Workflows webhook cannot take clicks back, so the buttons open the incident at the right box.
            if self.cfg.interactive and msg.event in RATE_EVENTS:
                card["actions"].append({"type": "Action.OpenUrl", "title": "Rate the analysis",
                                        "url": f"{msg.url}?do=rate"})
            if self.cfg.interactive and msg.event in APPLIED_EVENTS:
                card["actions"].append({"type": "Action.OpenUrl", "title": "Fix applied",
                                        "url": f"{msg.url}?do=applied"})
        return {"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}

    async def send(self, msg: Message) -> None:
        _check(await self.client.post(self.endpoint(), json=self.payload(msg)))


class TeamsBotChannel(TeamsChannel):
    """A Teams bot (Azure Bot registration): posts the card into a channel and takes button clicks back at
    /teams/messages (server.py). Rating and "fix applied" only; approving actions stays in the UI."""

    TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

    def __init__(self, cfg: NotificationConfig, client: httpx.AsyncClient):
        super().__init__(cfg, client)
        self._token: tuple[str, float] | None = None

    def secrets(self) -> list[str]:
        return [self.cfg.token_env] if self.cfg.token_env else []

    def card(self, msg: Message) -> dict[str, Any]:
        card = self.payload(msg)["attachments"][0]
        content = card["content"]
        if msg.incident_id:
            submit = []
            if msg.event in RATE_EVENTS:
                submit += [{"type": "Action.Submit", "title": t, "data": {"aiops": "rate", "vote": v,
                                                                          "incident": msg.incident_id}}
                           for t, v in (("Root cause correct", "correct"), ("Partly", "partial"),
                                        ("Wrong", "wrong"))]
            if msg.event in APPLIED_EVENTS:
                submit.append({"type": "Action.Submit", "title": "Fix applied",
                               "data": {"aiops": "applied", "incident": msg.incident_id}})
            # The bot takes clicks itself: drop the ?do= links the webhook card uses instead.
            links = [a for a in content.get("actions", []) if "?do=" not in a.get("url", "")]
            content["actions"] = submit + links
        return card

    async def token(self) -> str:
        if self._token and self._token[1] > time.time() + 60:
            return self._token[0]
        b = self.cfg.bot
        resp = _check(await self.client.post(self.TOKEN_URL.format(tenant=b.tenant_id), data={
            "grant_type": "client_credentials", "client_id": b.app_id,
            "client_secret": _env(self.cfg.token_env, "teams bot client secret"),
            "scope": "https://api.botframework.com/.default"}))
        data = resp.json()
        self._token = (data["access_token"], time.time() + int(data.get("expires_in", 3600)))
        return self._token[0]

    async def send(self, msg: Message) -> None:
        b = self.cfg.bot
        body = {"isGroup": True, "channelData": {"channel": {"id": self.cfg.channel}, "tenant": {"id": b.tenant_id}},
                "activity": {"type": "message", "summary": msg.title[:200], "attachments": [self.card(msg)]}}
        _check(await self.client.post(f"{b.service_url.rstrip('/')}/v3/conversations", json=body,
                                      headers={"Authorization": f"Bearer {await self.token()}"}))


class EmailChannel(Channel):
    """Plain-text mail through an SMTP relay."""

    def secrets(self) -> list[str]:
        return [self.cfg.smtp.password_env] if self.cfg.smtp.password_env else []

    def build(self, msg: Message) -> EmailMessage:
        m = EmailMessage()
        m["Subject"] = f"[AIOps {msg.severity}] {msg.title}"
        m["From"] = self.cfg.smtp.from_
        m["To"] = ", ".join(self.cfg.smtp.to)
        m["X-AIOps-Copilot"] = "true"  # loop guard for mailboxes that are also an email input
        m["X-AIOps-Event"] = msg.event
        m.set_content(_plain(msg) + "\n")
        return m

    def _deliver(self, m: EmailMessage) -> None:
        c = self.cfg.smtp
        password = _env(c.password_env, "smtp password") if c.password_env else None
        if c.ssl:
            server: smtplib.SMTP = smtplib.SMTP_SSL(c.host, c.port, timeout=20,
                                                   context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(c.host, c.port, timeout=20)
        with server:
            if c.starttls and not c.ssl:
                server.starttls(context=ssl.create_default_context())
            if c.username:
                server.login(c.username, password or "")
            server.send_message(m)

    async def send(self, msg: Message) -> None:
        if not self.cfg.smtp.to:
            raise NotificationError(f"{self.cfg.name}: smtp.to is empty")
        try:
            await asyncio.to_thread(self._deliver, self.build(msg))
        except (OSError, smtplib.SMTPException) as exc:
            raise NotificationError(f"smtp: {exc}") from exc


class GrafanaIrmChannel(Channel):
    """Grafana IRM (Grafana Cloud OnCall) "Formatted webhook" integration: url_env holds its URL. The same
    alert_uid opens and resolves one alert group."""

    DEFAULT_EVENTS = ["incident.opened", "incident.resolved"]

    def payload(self, msg: Message) -> dict[str, Any]:
        uid = msg.dedup_key if msg.event.startswith("incident.") else f"{msg.dedup_key}:{msg.event}"
        return {"alert_uid": uid, "title": msg.title, "state": "ok" if msg.resolved else "alerting",
                "message": _plain(msg), "link_to_upstream_details": msg.url, "image_url": None,
                "labels": {LOOP_LABEL: "true", "severity": msg.severity}}

    async def send(self, msg: Message) -> None:
        # Integrations that require a token take a service account token (alert-groups:write).
        headers = {"Authorization": _env(self.cfg.token_env, "grafana IRM token")} if self.cfg.token_env else {}
        _check(await self.client.post(self.endpoint(), json=self.payload(msg), headers=headers))


class PagerDutyChannel(Channel):
    """PagerDuty Events API v2: token_env holds the integration (routing) key."""

    DEFAULT_EVENTS = ["incident.opened", "incident.resolved"]

    def secrets(self) -> list[str]:
        return [self.cfg.token_env or "(token_env not set)"]

    def payload(self, msg: Message, key: str) -> dict[str, Any]:
        dedup = msg.dedup_key if msg.event.startswith("incident.") else f"{msg.dedup_key}:{msg.event}"
        if msg.resolved:
            return {"routing_key": key, "event_action": "resolve", "dedup_key": dedup}
        inc = msg.context.get("incident") or {}
        target = inc.get("target") or {}
        body: dict[str, Any] = {
            "routing_key": key, "event_action": "trigger", "dedup_key": dedup,
            "payload": {"summary": msg.title[:1024], "source": "aiops-copilot", "severity": msg.severity,
                        "component": target.get("workload") or target.get("pod") or target.get("host"),
                        "group": target.get("namespace"),
                        "class": (inc.get("analysis") or {}).get("category"),
                        "custom_details": {"text": msg.text, **dict(msg.facts), LOOP_LABEL: "true"}},
            "client": "AIOps Copilot",
        }
        if msg.url:
            body["client_url"] = msg.url
            body["links"] = [{"href": msg.url, "text": "Incident in AIOps Copilot"}]
        return body

    async def send(self, msg: Message) -> None:
        key = _env(self.cfg.token_env, "pagerduty routing key")
        _check(await self.client.post(self.endpoint("https://events.pagerduty.com/v2/enqueue"),
                                      json=self.payload(msg, key)))


class OpsgenieChannel(Channel):
    """Opsgenie Alert API (GenieKey), or Jira Service Management Ops alerts when url is
    https://api.atlassian.com/jsm/ops/api/<cloudId> (basic auth: auth.username + the API token)."""

    DEFAULT_EVENTS = ["incident.opened", "incident.resolved"]
    PRIORITY = {"critical": "P1", "warning": "P3", "info": "P5"}

    def secrets(self) -> list[str]:
        return [self.cfg.token_env or "(token_env not set)"]

    def _base(self) -> tuple[str, dict[str, str], httpx.BasicAuth | None]:
        key = _env(self.cfg.token_env, "opsgenie/JSM API key")
        url = self.endpoint("https://api.opsgenie.com").rstrip("/")
        if "/jsm/ops/" in url:
            return f"{url}/v1/alerts", {}, httpx.BasicAuth(self.cfg.auth.username or "", key)
        return f"{url}/v2/alerts", {"Authorization": f"GenieKey {key}"}, None

    async def send(self, msg: Message) -> None:
        base, headers, auth = self._base()
        alias = msg.dedup_key if msg.event.startswith("incident.") else f"{msg.dedup_key}:{msg.event}"
        if msg.resolved:
            params = {"identifierType": "alias"}
            ident = alias
            if auth is not None:
                # JSM Ops acts on alert ids only: look the open alert up by its alias first.
                resp = _check(await self.client.get(base, params={"query": f'alias:"{alias}" AND status:open'},
                                                    auth=auth))
                data = resp.json()
                rows = (data.get("values") or data.get("data") or []) if isinstance(data, dict) else []
                if not rows:
                    return  # already closed (or never opened)
                ident, params = rows[0]["id"], {}
            _check(await self.client.post(f"{base}/{ident}/close", params=params,
                                          json={"source": "aiops-copilot", "note": msg.title},
                                          headers=headers, auth=auth))
            return
        inc = msg.context.get("incident") or {}
        target = inc.get("target") or {}
        body = {"message": msg.title[:130], "alias": alias, "description": _plain(msg)[:15000],
                "priority": self.PRIORITY.get(msg.severity, "P3"), "source": "aiops-copilot",
                "entity": target.get("workload") or target.get("pod") or target.get("host"),
                "tags": [LOOP_LABEL, f"severity:{msg.severity}"]
                + ([f"namespace:{target['namespace']}"] if target.get("namespace") else []),
                "details": {**dict(msg.facts), LOOP_LABEL: "true"}}
        _check(await self.client.post(base, json=body, headers=headers, auth=auth))


class WebhookChannel(Channel):
    """Any HTTP endpoint: a flat JSON body by default, or `template` with {{ path }} placeholders."""

    def __init__(self, cfg: NotificationConfig, client: httpx.AsyncClient):
        super().__init__(cfg, client)
        self._own: httpx.AsyncClient | None = None

    def secrets(self) -> list[str]:
        a = self.cfg.auth
        return [e for e in (self.cfg.url_env, a.token_env, a.password_env) if e]

    def _client(self) -> httpx.AsyncClient:
        a = self.cfg.auth
        if not (a.token_env or a.username or a.headers or a.ca_file):
            return self.client
        if self._own is None:
            try:
                self._own = build_client(a, timeout=10)
            except RuntimeError as exc:
                raise NotificationError(str(exc)) from exc
        return self._own

    def payload(self, msg: Message) -> Any:
        if self.cfg.template is not None:
            return fill(self.cfg.template, msg.context)
        inc = msg.context.get("incident") or {}
        target = inc.get("target") or {}
        analysis = inc.get("analysis") or {}
        return {
            LOOP_LABEL: "true", "event": msg.event, "alertname": (msg.context.get("alert") or {}).get(
                "labels", {}).get("alertname"),
            "status": msg.status, "severity": msg.severity, "title": msg.title, "text": msg.text,
            "namespace": target.get("namespace"), "workload": target.get("workload"),
            "category": analysis.get("category"), "confidence": analysis.get("confidence"),
            "root_cause": analysis.get("root_cause"), "incident_id": inc.get("id"), "url": msg.url,
            "dedup_key": msg.dedup_key,
        }

    async def send(self, msg: Message) -> None:
        _check(await self._client().post(self.endpoint(), json=self.payload(msg)))


class _TicketChannel(WebhookChannel):
    """One ticket per incident (group), found again by the dedup key: opened creates it (or comments on the open
    one), later events comment, resolved closes it. Auth as for webhooks: basic (auth.username + password_env),
    or a bearer token (auth.token_env), an internal CA (auth.ca_file)."""

    DEFAULT_EVENTS = list(NOTIFY_EVENTS)
    CLOSE_EVENTS = {"incident.resolved", "verification.worked"}

    def base(self) -> str:
        return self.endpoint().rstrip("/")

    def body_text(self, msg: Message) -> str:
        return _plain(msg)

    async def find_open(self, msg: Message) -> Any:
        raise NotImplementedError

    async def create(self, msg: Message) -> None:
        raise NotImplementedError

    async def comment(self, ticket: Any, msg: Message) -> None:
        raise NotImplementedError

    async def close(self, ticket: Any, msg: Message) -> None:
        raise NotImplementedError

    async def send(self, msg: Message) -> None:
        if msg.event == "test":
            await self.create(msg)
            return
        ticket = await self.find_open(msg)
        if ticket is None:
            if msg.event == "incident.opened":
                await self.create(msg)
            return  # nothing open to update (closed by hand, or opened before this channel existed)
        await self.comment(ticket, msg)
        if msg.event in self.CLOSE_EVENTS:
            await self.close(ticket, msg)


class JiraChannel(_TicketChannel):
    """Jira Cloud or Data Center (REST API v2, plain-text bodies). Cloud: auth.username = the account e-mail,
    auth.password_env = an API token. Data Center: auth.token_env = a personal access token."""

    def label(self, msg: Message) -> str:
        return "aiops-" + re.sub(r"[^A-Za-z0-9_-]", "-", msg.dedup_key.split(":", 1)[-1])

    async def find_open(self, msg: Message) -> str | None:
        jql = f'project = "{self.cfg.ticket.project}" AND labels = "{self.label(msg)}" AND statusCategory != Done'
        body = {"jql": jql, "maxResults": 1, "fields": ["status"]}
        c = self._client()
        # Jira Cloud replaced /search with /search/jql (the old one answers 410); Data Center only has /search.
        resp = await c.post(f"{self.base()}/rest/api/2/search/jql", json=body)
        if resp.status_code in (404, 405, 410):
            resp = await c.post(f"{self.base()}/rest/api/2/search", json=body)
        issues = _check(resp).json().get("issues") or []
        return issues[0]["key"] if issues else None

    async def create(self, msg: Message) -> None:
        t = self.cfg.ticket
        fields = {"project": {"key": t.project}, "issuetype": {"name": t.issue_type}, "summary": msg.title[:250],
                  "description": self.body_text(msg)[:30000],
                  "labels": [LOOP_LABEL.replace("_", "-"), self.label(msg), *t.labels]}
        fields |= fill(t.fields, msg.context)
        _check(await self._client().post(f"{self.base()}/rest/api/2/issue", json={"fields": fields}))

    async def comment(self, ticket: str, msg: Message) -> None:
        _check(await self._client().post(f"{self.base()}/rest/api/2/issue/{ticket}/comment",
                                         json={"body": f"{msg.title}\n{self.body_text(msg)}"[:30000]}))

    async def close(self, ticket: str, msg: Message) -> None:
        name = self.cfg.ticket.resolve_transition
        if not name:
            return
        url = f"{self.base()}/rest/api/2/issue/{ticket}/transitions"
        found = [x for x in _check(await self._client().get(url)).json().get("transitions", [])
                 if x.get("name", "").lower() == name.lower()]
        if not found:
            raise NotificationError(f"jira {ticket}: no transition named {name!r}")
        _check(await self._client().post(url, json={"transition": {"id": found[0]["id"]}}))


class ServiceNowChannel(_TicketChannel):
    """ServiceNow Table API (default table incident). correlation_id = the dedup key finds the ticket again;
    work notes carry later events. A service account with the itil role (or a narrower custom role) is enough."""

    URGENCY = {"critical": "1", "warning": "2", "info": "3"}

    def table(self) -> str:
        return f"{self.base()}/api/now/table/{self.cfg.ticket.table}"

    async def find_open(self, msg: Message) -> str | None:
        resp = _check(await self._client().get(self.table(), params={
            "sysparm_query": f"correlation_id={msg.dedup_key}^active=true", "sysparm_limit": "1",
            "sysparm_fields": "sys_id,number"}))
        rows = resp.json().get("result") or []
        return rows[0]["sys_id"] if rows else None

    async def create(self, msg: Message) -> None:
        u = self.URGENCY.get(msg.severity, "2")
        body = {"short_description": msg.title[:160], "description": self.body_text(msg), "urgency": u,
                "impact": u, "correlation_id": msg.dedup_key, "correlation_display": "AIOps Copilot",
                "category": "software", "work_notes": f"{LOOP_LABEL}: true"}
        body |= fill(self.cfg.ticket.fields, msg.context)
        _check(await self._client().post(self.table(), json=body))

    async def comment(self, sys_id: str, msg: Message) -> None:
        if msg.event in self.CLOSE_EVENTS:
            return  # close() writes the notes
        _check(await self._client().patch(f"{self.table()}/{sys_id}",
                                          json={"work_notes": f"{msg.title}\n{self.body_text(msg)}"}))

    async def close(self, sys_id: str, msg: Message) -> None:
        body = fill(self.cfg.ticket.resolve_fields, msg.context) | {"work_notes": f"{msg.title}\n{msg.text}"}
        _check(await self._client().patch(f"{self.table()}/{sys_id}", json=body))


CHANNELS: dict[str, type[Channel]] = {
    "slack": SlackChannel, "teams": TeamsChannel, "teams_bot": TeamsBotChannel, "email": EmailChannel,
    "grafana_irm": GrafanaIrmChannel,
    "pagerduty": PagerDutyChannel, "opsgenie": OpsgenieChannel, "webhook": WebhookChannel,
    "jira": JiraChannel, "servicenow": ServiceNowChannel,
}
