"""Push adapters: one per tool that posts alerts to /webhook/<name> (docs/inputs.md).

Tools with a fixed payload (Alertmanager, Grafana, PagerDuty, Opsgenie, Splunk, Azure Monitor, CloudWatch
through SNS, Google Cloud Monitoring) are read in code. Tools whose webhook body is written by the user
(Datadog, Dynatrace, Zabbix, Kibana, OpenSearch) are a mapping preset over the generic adapter: the body
template in docs/inputs.md matches the preset, and `mapping` in the config overrides any field.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Mapping
from typing import Any

import httpx

from ..config import InputConfig
from ..models import Alert
from .base import InputError, get_path, is_resolved, make_alert, tags_to_labels, text


def _header(headers: Mapping[str, str], name: str) -> str | None:
    low = name.lower()
    return next((v for k, v in headers.items() if k.lower() == low), None)


class BaseAdapter:
    def __init__(self, cfg: InputConfig):
        self.cfg = cfg

    def verify(self, raw: bytes, headers: Mapping[str, str]) -> None:
        return None

    def alert(self, **kw: Any) -> Alert:
        labels = {**(kw.pop("labels", None) or {}), **self.cfg.labels}
        return make_alert(labels=labels, severity_map=self.cfg.severity_map, **kw)


# --- Alertmanager and Grafana (same webhook shape) ---------------------------------------------------


class AlertmanagerAdapter(BaseAdapter):
    """Alertmanager webhook_config, and Grafana Alerting's webhook contact point (same `alerts` list)."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        if not isinstance(payload, Mapping) or not isinstance(payload.get("alerts"), list):
            raise InputError(400, "expected an Alertmanager webhook payload with an 'alerts' list")
        out = []
        for item in payload["alerts"]:
            a = Alert.model_validate(item)
            labels = {**a.labels, **self.cfg.labels}
            out.append(make_alert(name=labels.get("alertname"), status=a.status, labels=labels,
                                  annotations=a.annotations, url=item.get("generatorURL") or None,
                                  fingerprint=a.fingerprint, starts_at=item.get("startsAt"),
                                  severity_map=self.cfg.severity_map)
                       .model_copy(update={"startsAt": a.startsAt}))
        return out


class GrafanaAdapter(AlertmanagerAdapter):
    """Grafana-managed alerts; labels such as grafana_folder are kept, the panel/dashboard URLs too."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        alerts = super().parse(payload, headers)
        for alert, item in zip(alerts, payload["alerts"], strict=False):
            for key in ("dashboardURL", "panelURL", "silenceURL"):
                if item.get(key):
                    alert.annotations.setdefault(key, item[key])
            if isinstance(item.get("valueString"), str) and item["valueString"]:
                alert.annotations.setdefault("value", item["valueString"][:500])
        return alerts


# --- PagerDuty v3 webhooks ---------------------------------------------------------------------------


class PagerDutyAdapter(BaseAdapter):
    """PagerDuty v3 webhook subscriptions: incident.triggered / reopened -> firing, incident.resolved ->
    resolved; other event types are acknowledged and ignored. Requests are signed (X-PagerDuty-Signature)."""

    FIRING = {"incident.triggered", "incident.reopened"}
    RESOLVED = {"incident.resolved"}

    def verify(self, raw: bytes, headers: Mapping[str, str]) -> None:
        if not self.cfg.signing_secret_env:
            return
        secret = os.environ.get(self.cfg.signing_secret_env, "")
        if not secret:
            raise InputError(503, f"signing secret {self.cfg.signing_secret_env} is not set")
        given = _header(headers, "X-PagerDuty-Signature") or ""
        expected = "v1=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(sig.strip(), expected) for sig in given.split(",")):
            raise InputError(401, "invalid PagerDuty signature")

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        event = payload.get("event") if isinstance(payload, Mapping) else None
        if not isinstance(event, Mapping):
            raise InputError(400, "expected a PagerDuty v3 webhook payload with an 'event' object")
        etype = event.get("event_type", "")
        if etype not in self.FIRING | self.RESOLVED:
            return []
        data = event.get("data") or {}
        priority = get_path(data, "priority.summary")
        severity = priority or {"high": "critical", "low": "warning"}.get(str(data.get("urgency", "")).lower())
        return [self.alert(
            name=data.get("title"), status="resolved" if etype in self.RESOLVED else "firing",
            labels={"service": get_path(data, "service.summary"), "pagerduty_incident": data.get("number"),
                    "pagerduty_urgency": data.get("urgency")},
            severity=severity, summary=data.get("title"), url=data.get("html_url"),
            fingerprint=f"pagerduty:{data.get('id')}", starts_at=data.get("created_at") or event.get("occurred_at"))]


# --- Opsgenie / Jira Service Management Operations ---------------------------------------------------


class OpsgenieAdapter(BaseAdapter):
    """Opsgenie (and JSM Operations) outgoing webhook: action Create -> firing, Close -> resolved."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        alert = payload.get("alert") if isinstance(payload, Mapping) else None
        if not isinstance(alert, Mapping):
            raise InputError(400, "expected an Opsgenie webhook payload with an 'alert' object")
        action = str(payload.get("action", "")).lower()
        if action not in ("create", "close"):
            return []
        details = alert.get("details") if isinstance(alert.get("details"), Mapping) else {}
        labels = {**tags_to_labels(alert.get("tags")), **{k: v for k, v in details.items() if isinstance(v, str)}}
        if alert.get("entity"):
            labels.setdefault("entity", alert["entity"])
        return [self.alert(
            name=alert.get("message"), status="resolved" if action == "close" else "firing", labels=labels,
            severity=alert.get("priority"), description=alert.get("description"),
            fingerprint=f"opsgenie:{alert.get('alertId') or alert.get('alias')}",
            starts_at=alert.get("createdAt"))]


# --- Splunk webhook alert action ---------------------------------------------------------------------


class SplunkAdapter(BaseAdapter):
    """Splunk's webhook alert action: search_name plus the first result row. Splunk sends no recovery, so
    these alerts never resolve by themselves; repeated triggers are deduplicated by search and host."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        if not isinstance(payload, Mapping) or "search_name" not in payload:
            raise InputError(400, "expected a Splunk webhook payload with 'search_name'")
        result = payload.get("result") if isinstance(payload.get("result"), Mapping) else {}
        labels = {k: v for k, v in result.items() if isinstance(v, str) and not k.startswith("_") and len(v) < 256}
        msg = result.get("_raw") or result.get("message")
        return [self.alert(
            name=payload["search_name"], status="firing", labels=labels,
            severity=result.get("severity") or result.get("urgency"), summary=payload["search_name"],
            description=text(msg)[:1000] if msg else None, url=payload.get("results_link"),
            fingerprint=f"splunk:{payload['search_name']}:{result.get('host', '')}")]


# --- Azure Monitor (common alert schema) -------------------------------------------------------------


class AzureMonitorAdapter(BaseAdapter):
    """Azure Monitor action group webhook with the common alert schema enabled."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        ess = get_path(payload, "data.essentials")
        if not isinstance(ess, Mapping):
            raise InputError(400, "expected the Azure Monitor common alert schema (data.essentials)")
        targets = ess.get("alertTargetIDs") or []
        items = ess.get("configurationItems") or []
        labels: dict[str, Any] = {
            "azure_resource_id": targets[0] if targets else None,
            "azure_resource": targets[0].rstrip("/").rsplit("/", 1)[-1] if targets else None,
            "monitoring_service": ess.get("monitoringService"), "signal_type": ess.get("signalType"),
            "host": items[0] if items else None,
        }
        for cond in get_path(payload, "data.alertContext.condition.allOf") or []:
            labels.update(tags_to_labels(cond.get("dimensions")))
        return [self.alert(
            name=ess.get("alertRule"), status="resolved" if ess.get("monitorCondition") == "Resolved" else "firing",
            labels=labels, severity=ess.get("severity"), description=ess.get("description"),
            fingerprint=f"azure:{ess.get('originAlertId') or ess.get('alertId')}", starts_at=ess.get("firedDateTime"))]


# --- AWS CloudWatch alarms through SNS ---------------------------------------------------------------

_SNS_HOST = re.compile(r"^sns\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$")
_CW_DIMENSIONS = {"Namespace": "namespace", "PodName": "pod", "InstanceId": "host", "ClusterName": "cluster",
                  "Service": "service", "DBInstanceIdentifier": "database", "FunctionName": "service"}


class CloudWatchAdapter(BaseAdapter):
    """CloudWatch alarm -> SNS topic -> HTTPS subscription. The subscription is confirmed automatically
    (only an https SubscribeURL on an sns.<region>.amazonaws.com host is followed). ALARM -> firing,
    OK -> resolved, INSUFFICIENT_DATA is ignored. SNS cannot send headers: put the token in ?token=."""

    async def handshake(self, payload: Any, headers: Mapping[str, str]) -> dict[str, Any] | None:
        mtype = _header(headers, "x-amz-sns-message-type") or (payload or {}).get("Type")
        if mtype not in ("SubscriptionConfirmation", "UnsubscribeConfirmation"):
            return None
        if mtype == "UnsubscribeConfirmation":
            return {"status": "ignored", "reason": "unsubscribe confirmation"}
        url = httpx.URL(str(payload.get("SubscribeURL", "")))
        if url.scheme != "https" or not _SNS_HOST.match(url.host or ""):
            raise InputError(400, "SubscribeURL is not an https sns.<region>.amazonaws.com address")
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
        if resp.status_code >= 400:
            raise InputError(502, f"SNS subscription confirmation failed: HTTP {resp.status_code}")
        return {"status": "subscribed", "topic": payload.get("TopicArn")}

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        msg = payload
        if isinstance(payload, Mapping) and "Message" in payload:
            try:
                msg = json.loads(payload["Message"])
            except (TypeError, ValueError) as exc:
                raise InputError(400, "SNS Message is not a CloudWatch alarm (JSON)") from exc
        if not isinstance(msg, Mapping) or "AlarmName" not in msg:
            raise InputError(400, "expected a CloudWatch alarm (AlarmName) in the SNS message")
        state = msg.get("NewStateValue")
        if state not in ("ALARM", "OK"):
            return []
        labels: dict[str, Any] = {"aws_region": msg.get("Region"), "aws_account": msg.get("AWSAccountId"),
                                  "metric": get_path(msg, "Trigger.MetricName"),
                                  "metric_namespace": get_path(msg, "Trigger.Namespace")}
        for dim in get_path(msg, "Trigger.Dimensions") or []:
            name, value = dim.get("name") or dim.get("Name"), dim.get("value") or dim.get("Value")
            if name:
                labels[_CW_DIMENSIONS.get(name, name)] = value
        return [self.alert(
            name=msg["AlarmName"], status="resolved" if state == "OK" else "firing", labels=labels,
            summary=msg.get("AlarmDescription"), description=msg.get("NewStateReason"),
            fingerprint=f"cloudwatch:{msg.get('AlarmArn') or msg['AlarmName']}", starts_at=msg.get("StateChangeTime"))]


# --- Google Cloud Monitoring -------------------------------------------------------------------------


class GcpMonitoringAdapter(BaseAdapter):
    """Cloud Monitoring webhook notification channel (incident.state open / closed)."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        inc = payload.get("incident") if isinstance(payload, Mapping) else None
        if not isinstance(inc, Mapping):
            raise InputError(400, "expected a Cloud Monitoring webhook payload with an 'incident' object")
        labels: dict[str, Any] = {"gcp_resource_type": get_path(inc, "resource.type"),
                                  "gcp_project": get_path(inc, "scoping_project_id")}
        labels.update(get_path(inc, "resource.labels") or {})
        labels.update(get_path(inc, "metric.labels") or {})
        labels.update(inc.get("policy_user_labels") or {})
        if "instance_id" in labels:
            labels.setdefault("host", labels["instance_id"])
        return [self.alert(
            name=inc.get("policy_name") or inc.get("condition_name"),
            status="resolved" if str(inc.get("state", "")).lower() == "closed" else "firing", labels=labels,
            severity=inc.get("severity"), summary=inc.get("summary"), url=inc.get("url"),
            fingerprint=f"gcp:{inc.get('incident_id')}", starts_at=inc.get("started_at"))]


# --- Generic mapping and the presets built on it -----------------------------------------------------

_FIELDS = {"status", "alertname", "severity", "summary", "description", "url", "id", "starts_at", "tags"}


class GenericAdapter(BaseAdapter):
    """Any JSON webhook: `mapping` says where each field is ("$.path" or a constant). Keys other than the
    known fields become labels; "annotations.<key>" becomes an annotation; `tags` merges k:v tags."""

    DEFAULT_MAPPING: dict[str, str] = {"alertname": "$.alertname", "status": "$.status", "severity": "$.severity",
                                       "summary": "$.summary", "description": "$.description", "id": "$.id"}
    DEFAULT_ITEMS: str | None = None
    DEFAULT_RESOLVED: list[str] = []
    DEFAULT_SEVERITY: dict[str, str] = {}
    REQUIRED = "alertname"

    def __init__(self, cfg: InputConfig):
        super().__init__(cfg)
        self.mapping = {**self.DEFAULT_MAPPING, **cfg.mapping}
        self.items = cfg.items or self.DEFAULT_ITEMS
        self.resolved = [*self.DEFAULT_RESOLVED, *cfg.resolved_values]
        self.severity_map = {**self.DEFAULT_SEVERITY, **cfg.severity_map}
        self.passthrough = cfg.kind == "generic" and not cfg.mapping

    def _value(self, obj: Any, spec: str) -> Any:
        return get_path(obj, spec) if spec.startswith("$") else spec

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        if self.items:
            rows = get_path(payload, self.items)
            if not isinstance(rows, list):
                raise InputError(400, f"{self.items} is not a list in the payload")
        else:
            rows = payload if isinstance(payload, list) else [payload]
        out = []
        for row in rows:
            vals = {k: self._value(row, v) for k, v in self.mapping.items()}
            if self.passthrough and isinstance(row, Mapping):
                # No mapping configured: every other top-level scalar becomes a label (namespace, pod, ...).
                mapped = {v.removeprefix("$.") for v in self.mapping.values()}
                vals.update({k: v for k, v in row.items()
                             if k not in mapped and k not in vals and isinstance(v, str | int | float | bool)})
            if not text(vals.get(self.REQUIRED)):
                raise InputError(400, f"no {self.REQUIRED} at {self.mapping.get(self.REQUIRED)} in the payload")
            labels: dict[str, Any] = tags_to_labels(vals.get("tags"))
            annotations: dict[str, Any] = {}
            for k, v in vals.items():
                if k in _FIELDS or v is None or isinstance(v, Mapping | list):
                    continue
                if k.startswith("annotations."):
                    annotations[k.removeprefix("annotations.")] = v
                else:
                    labels[k] = v
            status = vals.get("status")
            ident = text(vals.get("id"))
            out.append(make_alert(
                name=text(vals.get("alertname")),
                status="resolved" if status is not None and is_resolved(status, self.resolved) else "firing",
                labels={**labels, **self.cfg.labels}, severity=vals.get("severity"),
                summary=text(vals.get("summary")), description=text(vals.get("description")),
                url=text(vals.get("url")), fingerprint=f"{self.cfg.name}:{ident}" if ident else None,
                starts_at=vals.get("starts_at"), annotations=annotations, severity_map=self.severity_map))
        return out


class DatadogAdapter(GenericAdapter):
    """Datadog Webhooks integration with the payload template in docs/inputs.md."""

    DEFAULT_MAPPING = {"alertname": "$.title", "status": "$.transition", "severity": "$.priority",
                       "description": "$.body", "url": "$.link", "id": "$.cycle", "starts_at": "$.date",
                       "tags": "$.tags", "host": "$.host", "datadog_monitor": "$.alert_id"}
    DEFAULT_RESOLVED = ["Recovered"]

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        alerts = super().parse(payload, headers)
        for a in alerts:  # "Warn" transitions without a priority are warnings
            if "severity" not in a.labels and str(get_path(payload, "transition")).lower() == "warn":
                a.labels["severity"] = "warning"
            if a.fingerprint is None and get_path(payload, "alert_id"):
                a.fingerprint = f"{self.cfg.name}:{get_path(payload, 'alert_id')}:{get_path(payload, 'host') or ''}"
        return alerts


class DynatraceAdapter(GenericAdapter):
    """Dynatrace problem notification (custom integration) with the payload template in docs/inputs.md."""

    DEFAULT_MAPPING = {"alertname": "$.ProblemTitle", "status": "$.State", "severity": "$.ProblemSeverity",
                       "description": "$.ProblemDetailsText", "url": "$.ProblemURL", "id": "$.ProblemID",
                       "tags": "$.Tags", "impacted_entity": "$.ImpactedEntity", "dynatrace_impact": "$.ProblemImpact"}
    DEFAULT_RESOLVED = ["RESOLVED", "CLOSED", "MERGED"]
    DEFAULT_SEVERITY = {"AVAILABILITY": "critical", "ERROR": "critical", "PERFORMANCE": "warning",
                        "RESOURCE_CONTENTION": "warning", "RESOURCE": "warning", "CUSTOM_ALERT": "warning",
                        "MONITORING_UNAVAILABLE": "info", "INFO": "info"}


class ZabbixAdapter(GenericAdapter):
    """Zabbix webhook media type with the script in docs/inputs.md (EVENT.VALUE 1 = problem, 0 = recovery)."""

    DEFAULT_MAPPING = {"alertname": "$.name", "status": "$.value", "severity": "$.severity", "host": "$.host",
                       "id": "$.event_id", "tags": "$.tags", "description": "$.opdata", "url": "$.url",
                       "starts_at": "$.clock"}
    DEFAULT_SEVERITY = {"high": "critical", "disaster": "critical", "average": "warning", "warning": "warning",
                        "information": "info", "not classified": "info"}

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        if isinstance(payload, Mapping) and isinstance(payload.get("tags"), str):
            try:  # {EVENT.TAGSJSON} arrives as a JSON string
                payload = {**payload, "tags": json.loads(payload["tags"])}
            except ValueError:
                pass
        return super().parse(payload, headers)


class KibanaAdapter(GenericAdapter):
    """Kibana alerting webhook connector ("for each alert") with the body template in docs/inputs.md."""

    DEFAULT_MAPPING = {"alertname": "$.rule", "status": "$.action_group", "severity": "$.severity",
                       "description": "$.reason", "url": "$.url", "id": "$.alert_id", "tags": "$.tags",
                       "starts_at": "$.date", "kibana_rule_id": "$.rule_id"}
    DEFAULT_RESOLVED = ["recovered"]


class OpenSearchAdapter(GenericAdapter):
    """OpenSearch alerting monitor with a custom webhook and the message template in docs/inputs.md."""

    DEFAULT_MAPPING = {"alertname": "$.monitor", "status": "$.state", "severity": "$.severity",
                       "description": "$.trigger", "id": "$.alert_id", "starts_at": "$.period_end",
                       "opensearch_monitor_id": "$.monitor_id"}
    DEFAULT_RESOLVED = ["COMPLETED"]
    DEFAULT_SEVERITY = {"1": "critical", "2": "critical", "3": "warning", "4": "info", "5": "info"}


PUSH_ADAPTERS: dict[str, type] = {
    "alertmanager": AlertmanagerAdapter, "grafana": GrafanaAdapter, "pagerduty": PagerDutyAdapter,
    "opsgenie": OpsgenieAdapter, "splunk": SplunkAdapter, "azure_monitor": AzureMonitorAdapter,
    "cloudwatch": CloudWatchAdapter, "gcp_monitoring": GcpMonitoringAdapter, "generic": GenericAdapter,
    "datadog": DatadogAdapter, "dynatrace": DynatraceAdapter, "zabbix": ZabbixAdapter,
    "elasticsearch": KibanaAdapter, "opensearch": OpenSearchAdapter,
}
