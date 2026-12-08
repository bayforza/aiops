"""Poll sources: the copilot reads the tool's API (or a mailbox) when the tool cannot reach the copilot.

Every request here is a read. The tool's own configuration is never changed.
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import imaplib
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

import httpx

from ..config import InputConfig
from ..httpclient import build_client
from ..models import Alert
from .base import InputError, get_path, make_alert, tags_to_labels

log = logging.getLogger("aiops.inputs")


def wanted(alert: Alert, cfg: InputConfig) -> bool:
    ns = alert.labels.get("namespace")
    if cfg.namespaces and ns not in cfg.namespaces:
        return False
    if ns and ns in cfg.exclude_namespaces:
        return False
    if cfg.severities and alert.labels.get("severity") not in cfg.severities:
        return False
    return True


class StatePoller:
    """Polls a list of active alerts and reports what is new and what disappeared since the last poll."""

    def __init__(self, cfg: InputConfig, client: httpx.AsyncClient | None = None):
        if not cfg.url:
            raise ValueError(f"input {cfg.name!r}: mode poll needs url")
        self.cfg = cfg
        self.url = cfg.url.rstrip("/")
        self.client = client or self.make_client()
        self._active: dict[str, Alert] = {}

    def make_client(self) -> httpx.AsyncClient:
        return build_client(self.cfg.auth, timeout=20)

    async def fetch(self) -> list[Alert]:
        raise NotImplementedError

    def alert(self, **kw: Any) -> Alert:
        labels = {**(kw.pop("labels", None) or {}), **self.cfg.labels}
        return make_alert(labels=labels, severity_map=self.cfg.severity_map, **kw)

    async def poll_once(self) -> tuple[list[Alert], list[Alert]]:
        current = {}
        for alert in await self.fetch():
            if wanted(alert, self.cfg):
                current[alert.fingerprint or str(sorted(alert.labels.items()))] = alert
        new = [a for k, a in current.items() if k not in self._active]
        gone = [a.model_copy(update={"status": "resolved"}) for k, a in self._active.items() if k not in current]
        self._active = current
        return new, gone


class AlertmanagerPoller(StatePoller):
    """Alertmanager v2 API: GET /api/v2/alerts (active, not silenced or inhibited unless asked)."""

    async def fetch(self) -> list[Alert]:
        include = "true" if self.cfg.include_silenced else "false"
        resp = await self.client.get(f"{self.url}/api/v2/alerts", params={
            "active": "true", "silenced": include, "inhibited": include, "unprocessed": "false"})
        resp.raise_for_status()
        return [Alert(status="firing", labels={**(i.get("labels") or {}), **self.cfg.labels},
                      annotations=i.get("annotations") or {}, startsAt=i.get("startsAt"),
                      fingerprint=i.get("fingerprint")) for i in resp.json()]


_ZABBIX_SEVERITY = {"0": "info", "1": "info", "2": "warning", "3": "warning", "4": "critical", "5": "critical"}


class ZabbixPoller(StatePoller):
    """Zabbix API (6.4+, API token as bearer): problem.get for open problems, event.get for their hosts."""

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        url = self.url if self.url.endswith("api_jsonrpc.php") else f"{self.url}/api_jsonrpc.php"
        resp = await self.client.post(url, json={"jsonrpc": "2.0", "method": method, "params": params, "id": 1})
        resp.raise_for_status()
        body = resp.json()
        if "error" in body:
            raise RuntimeError(f"zabbix {method}: {body['error'].get('data') or body['error'].get('message')}")
        return body.get("result") or []

    async def fetch(self) -> list[Alert]:
        problems = await self._call("problem.get", {"output": "extend", "selectTags": "extend", "recent": False,
                                                    **self.cfg.query})
        hosts: dict[str, str] = {}
        if problems:
            events = await self._call("event.get", {"eventids": [p["eventid"] for p in problems],
                                                    "selectHosts": ["host"], "output": ["eventid"]})
            hosts = {e["eventid"]: (e.get("hosts") or [{}])[0].get("host", "") for e in events}
        return [self.alert(name=p.get("name"), status="firing",
                           labels={**tags_to_labels(p.get("tags")), "host": hosts.get(p["eventid"])},
                           severity=_ZABBIX_SEVERITY.get(str(p.get("severity")), p.get("severity")),
                           fingerprint=f"{self.cfg.name}:{p['eventid']}", starts_at=p.get("clock"))
                for p in problems]


class DynatracePoller(StatePoller):
    """Dynatrace Problems API v2: open problems. token_env holds an API token with problems.read."""

    def make_client(self) -> httpx.AsyncClient:
        headers = dict(self.cfg.auth.headers)
        env = self.cfg.auth.token_env
        if env:
            token = os.environ.get(env, "")
            if not token:
                raise RuntimeError(f"dynatrace: environment variable {env} is not set")
            headers["Authorization"] = token if " " in token else f"Api-Token {token}"
        return httpx.AsyncClient(timeout=20, headers=headers, verify=self.cfg.auth.ca_file or True)

    async def fetch(self) -> list[Alert]:
        params = {"problemSelector": 'status("open")', "pageSize": 200, **self.cfg.query}
        resp = await self.client.get(f"{self.url}/api/v2/problems", params=params)
        resp.raise_for_status()
        out = []
        for p in resp.json().get("problems", []):
            entities = [e.get("name") for e in p.get("impactedEntities") or [] if e.get("name")]
            labels = tags_to_labels([{"key": t.get("key"), "value": t.get("value")} for t in p.get("entityTags") or []])
            labels["impacted_entity"] = ", ".join(entities)
            out.append(self.alert(name=p.get("title"), status="firing", labels=labels,
                                  severity=p.get("severityLevel"), fingerprint=f"{self.cfg.name}:{p.get('problemId')}",
                                  starts_at=p.get("startTime"), summary=p.get("displayId")))
        return out


def _field(doc: Mapping[str, Any], dotted: str) -> Any:
    """Kibana alert documents use flat dotted keys or nested objects; read either."""
    return doc[dotted] if dotted in doc else get_path(doc, dotted)


class KibanaAlertsPoller(StatePoller):
    """Kibana alerts-as-data indices (default .alerts-*): documents with kibana.alert.status "active"."""

    async def fetch(self) -> list[Alert]:
        index = self.cfg.index or ".alerts-*"
        body = {"size": 500, "query": {"bool": {"filter": [{"term": {"kibana.alert.status": "active"}},
                                                           *([self.cfg.query] if self.cfg.query else [])]}}}
        resp = await self.client.post(f"{self.url}/{index}/_search", json=body)
        resp.raise_for_status()
        out = []
        for hit in get_path(resp.json(), "hits.hits") or []:
            src = hit.get("_source") or {}
            labels = {k: _field(src, k) for k in ("host.name", "service.name", "kubernetes.namespace",
                                                   "kubernetes.pod.name", "kubernetes.deployment.name")}
            labels = {"host": labels["host.name"], "service": labels["service.name"],
                      "namespace": labels["kubernetes.namespace"], "pod": labels["kubernetes.pod.name"],
                      "deployment": labels["kubernetes.deployment.name"]}
            labels.update(tags_to_labels(_field(src, "kibana.alert.rule.tags")))
            out.append(self.alert(
                name=_field(src, "kibana.alert.rule.name"), status="firing", labels=labels,
                severity=_field(src, "kibana.alert.severity"), description=_field(src, "kibana.alert.reason"),
                fingerprint=f"{self.cfg.name}:{_field(src, 'kibana.alert.uuid') or hit.get('_id')}",
                starts_at=_field(src, "kibana.alert.start")))
        return out


_OS_SEVERITY = {"1": "critical", "2": "critical", "3": "warning", "4": "info", "5": "info"}


class OpenSearchAlertsPoller(StatePoller):
    """OpenSearch alerting plugin: GET _plugins/_alerting/monitors/alerts?alertState=ACTIVE."""

    async def fetch(self) -> list[Alert]:
        resp = await self.client.get(f"{self.url}/_plugins/_alerting/monitors/alerts",
                                     params={"alertState": "ACTIVE", "size": 500, **self.cfg.query})
        resp.raise_for_status()
        return [self.alert(name=a.get("monitor_name"), status="firing",
                           labels={"opensearch_trigger": a.get("trigger_name")},
                           severity=_OS_SEVERITY.get(str(a.get("severity")), a.get("severity")),
                           fingerprint=f"{self.cfg.name}:{a.get('id')}", starts_at=a.get("start_time"))
                for a in resp.json().get("alerts", [])]


class EmailPoller:
    """Reads unseen mails from an IMAP folder and turns the ones a rule matches into alerts.

    A rule's named regex groups become labels (alertname, severity, host, namespace, ...). A mail matching
    `resolved_subject` resolves the alert with the same name and host. Mails no rule matches are marked
    seen too (with mark_seen) and logged, so they are not read again on every poll.
    """

    def __init__(self, cfg: InputConfig):
        if cfg.imap is None or not cfg.rules:
            raise ValueError(f"input {cfg.name!r}: kind email needs imap and at least one rule")
        self.cfg = cfg
        self.imap = cfg.imap
        self._compiled = [(r, re.compile(r.subject) if r.subject else None,
                           re.compile(r.body, re.S) if r.body else None,
                           re.compile(r.resolved_subject) if r.resolved_subject else None) for r in cfg.rules]

    def _read(self) -> list[email.message.EmailMessage]:
        password = os.environ.get(self.imap.password_env, "")
        if not password:
            raise RuntimeError(f"email: environment variable {self.imap.password_env} is not set")
        conn = imaplib.IMAP4_SSL(self.imap.host, self.imap.port) if self.imap.ssl else \
            imaplib.IMAP4(self.imap.host, self.imap.port)
        try:
            conn.login(self.imap.username, password)
            conn.select(self.imap.folder, readonly=not self.imap.mark_seen)
            _, data = conn.search(None, "UNSEEN")
            msgs = []
            for num in (data[0] or b"").split()[:200]:
                _, parts = conn.fetch(num, "(RFC822)")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw:
                    msgs.append(email.message_from_bytes(raw, policy=email.policy.default))
            return msgs
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass

    def parse_message(self, msg: email.message.EmailMessage) -> Alert | None:
        subject = str(msg.get("Subject", ""))
        sender = str(msg.get("From", ""))
        if msg.get("X-AIOps-Copilot"):
            return None  # the copilot's own email notification (loop guard)
        part = msg.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part is not None else ""
        for rule, subj_re, body_re, resolved_re in self._compiled:
            if rule.from_ and rule.from_.lower() not in sender.lower():
                continue
            resolved = bool(resolved_re and resolved_re.search(subject))
            groups: dict[str, str] = {}
            m = (resolved_re.search(subject) if resolved else None) or (subj_re.search(subject) if subj_re else None)
            if subj_re and not m and not resolved:
                continue
            if m:
                groups.update({k: v for k, v in m.groupdict().items() if v})
            if body_re:
                bm = body_re.search(body)
                if bm:
                    groups.update({k: v for k, v in bm.groupdict().items() if v})
                elif not subj_re:
                    continue
            labels = {**rule.labels, **groups, **self.cfg.labels}
            name = labels.pop("alertname", None) or subject
            return make_alert(name=name, status="resolved" if resolved else "firing", labels=labels,
                              summary=subject, description=body[:1000] or None,
                              fingerprint=f"{self.cfg.name}:{name}:{labels.get('host', '')}",
                              severity_map=self.cfg.severity_map)
        log.info("email input %s: no rule matched %r", self.cfg.name, subject[:120])
        return None

    async def poll_once(self) -> tuple[list[Alert], list[Alert]]:
        msgs = await asyncio.to_thread(self._read)
        alerts = [a for a in (self.parse_message(m) for m in msgs) if a is not None and wanted(a, self.cfg)]
        return alerts, []


POLLERS: dict[str, type] = {
    "alertmanager": AlertmanagerPoller, "zabbix": ZabbixPoller, "dynatrace": DynatracePoller,
    "elasticsearch": KibanaAlertsPoller, "opensearch": OpenSearchAlertsPoller,
}


def build_poller(cfg: InputConfig) -> Any:
    if cfg.kind == "email":
        return EmailPoller(cfg)
    cls = POLLERS.get(cfg.kind)
    if cls is None:
        raise InputError(400, f"input {cfg.name!r}: kind {cfg.kind} cannot be polled; use mode webhook")
    return cls(cfg)
