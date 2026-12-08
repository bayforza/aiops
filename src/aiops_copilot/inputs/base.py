"""The input interface: every alert source turns its own payload into the common ``Alert`` model.

Push sources (a tool posts to ``/webhook/<name>``) implement ``parse``; poll sources (the copilot reads the
tool's API or a mailbox) implement ``poll_once``. Everything after that, grouping, analysis, notification,
is the same for every source (docs/inputs.md).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from ..config import InputConfig
from ..models import Alert

# Labels the hub adds to every alert, so the UI and the statistics show where it came from.
SOURCE_LABEL = "aiops_source"
SOURCE_KIND_LABEL = "aiops_source_kind"
# Notifications the copilot sends carry this label; an input that receives one back drops it (no loops).
LOOP_LABEL = "aiops_copilot"


class InputError(Exception):
    """A request the input refuses; ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class PushAdapter(Protocol):
    cfg: InputConfig

    def verify(self, raw: bytes, headers: Mapping[str, str]) -> None:
        """Raise InputError when the tool's own signature does not match (tools that sign requests)."""

    def parse(self, payload: Any, headers: Mapping[str, str]) -> list[Alert]:
        """The alerts in one request (firing and resolved). Raise InputError(400) on a payload it cannot read."""


class Poller(Protocol):
    cfg: InputConfig

    async def poll_once(self) -> tuple[list[Alert], list[Alert]]:
        """New firing alerts since the last poll, and alerts that disappeared (returned as resolved)."""


# --- helpers shared by the adapters ------------------------------------------------------------------

_SEVERITY = {
    "critical": "critical", "crit": "critical", "disaster": "critical", "high": "critical", "fatal": "critical",
    "emergency": "critical", "p1": "critical", "p2": "critical", "sev0": "critical", "sev1": "critical",
    "error": "critical",
    "warning": "warning", "warn": "warning", "major": "warning", "average": "warning", "medium": "warning",
    "p3": "warning", "sev2": "warning", "moderate": "warning",
    "info": "info", "information": "info", "informational": "info", "low": "info", "minor": "info",
    "not classified": "info", "ok": "info", "p4": "info", "p5": "info", "sev3": "info", "sev4": "info",
    "notice": "info", "debug": "info",
}


def normalize_severity(value: Any, extra: Mapping[str, str] | None = None) -> str | None:
    """Map a tool's severity (P1, Sev2, Disaster, high, ...) onto critical | warning | info."""
    if value is None or value == "":
        return None
    key = str(value).strip().lower()
    if extra:
        lowered = {k.lower(): v for k, v in extra.items()}
        if key in lowered:
            return lowered[key]
    return _SEVERITY.get(key, key)


_PATH_TOKEN = re.compile(r"\.?([^.\[\]]+)|\[(\d+)\]")


def get_path(obj: Any, path: str) -> Any:
    """A small JSONPath: ``$.a.b[0].c`` or ``a.b.0.c``. Missing keys give None, never an exception."""
    p = path.strip()
    if p.startswith("$"):
        p = p[1:]
    cur = obj
    for name, index in _PATH_TOKEN.findall(p):
        if cur is None:
            return None
        if index:
            cur = cur[int(index)] if isinstance(cur, list) and int(index) < len(cur) else None
        elif isinstance(cur, Mapping):
            cur = cur.get(name)
        elif isinstance(cur, list) and name.isdigit():
            cur = cur[int(name)] if int(name) < len(cur) else None
        else:
            return None
    return cur


def text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, list | tuple):
        return ", ".join(str(v) for v in value)
    s = str(value).strip()
    return s or None


def tags_to_labels(tags: Any) -> dict[str, str]:
    """Tags as ["k:v", "k=v", "plain"], a dict, a "k:v,k2:v2" string or [{"tag": k, "value": v}] -> labels."""
    out: dict[str, str] = {}
    if not tags:
        return out
    if isinstance(tags, Mapping):
        return {str(k): str(v) for k, v in tags.items() if v is not None}
    if isinstance(tags, str):
        tags = [t.strip() for t in re.split(r"," if "," in tags else r"\s+", tags) if t.strip()]
    for t in tags:
        if isinstance(t, Mapping):
            k = t.get("tag") or t.get("key") or t.get("name")
            v = t.get("value")
            if k:
                out[str(k)] = "" if v is None else str(v)
            continue
        s = str(t)
        for sep in (":", "="):
            if sep in s:
                k, v = s.split(sep, 1)
                out[k.strip()] = v.strip()
                break
    return out


# Common label names from other tools -> the names the copilot's target resolution reads
# (namespace, pod, deployment, host, vm, service, database; docs/sources.md).
_LABEL_ALIASES = {
    "kube_namespace": "namespace", "k8s.namespace.name": "namespace", "k8s_namespace": "namespace",
    "kubernetes_namespace": "namespace", "namespace_name": "namespace",
    "pod_name": "pod", "kube_pod": "pod", "k8s.pod.name": "pod", "kubernetes_pod_name": "pod",
    "kube_deployment": "deployment", "k8s.deployment.name": "deployment", "deployment_name": "deployment",
    "kube_container_name": "container", "container_name": "container", "k8s.container.name": "container",
    "hostname": "host", "host_name": "host", "host.name": "host",
    "service_name": "service", "service.name": "service", "dt.entity.service": "service",
}


def canonical_labels(labels: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in labels.items():
        if v is None or v == "":
            continue
        key = _LABEL_ALIASES.get(k, k)
        out.setdefault(key, str(v))
    return out


def parse_time(value: Any) -> datetime | None:
    """ISO 8601 strings and epoch seconds or milliseconds."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float) or (isinstance(value, str) and value.isdigit()):
        n = float(value)
        if n > 1e12:
            n /= 1000
        from datetime import UTC  # noqa: PLC0415

        return datetime.fromtimestamp(n, UTC)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def make_alert(*, name: str | None, status: str, labels: Mapping[str, Any] | None = None,
               severity: Any = None, summary: str | None = None, description: str | None = None,
               url: str | None = None, fingerprint: str | None = None, starts_at: Any = None,
               annotations: Mapping[str, Any] | None = None, severity_map: Mapping[str, str] | None = None) -> Alert:
    """Build an Alert the rest of the copilot understands; empty values are left out."""
    lab = canonical_labels(labels or {})
    lab["alertname"] = text(name) or lab.get("alertname") or "unknown"
    sev = normalize_severity(severity if severity is not None else lab.get("severity"), severity_map)
    if sev:
        if lab.get("severity") and lab["severity"] != sev:
            lab.setdefault("severity_raw", lab["severity"])
        elif severity is not None and str(severity) != sev:
            lab.setdefault("severity_raw", str(severity))
        lab["severity"] = sev
    ann = {k: str(v) for k, v in (annotations or {}).items() if v not in (None, "")}
    if summary:
        ann.setdefault("summary", summary)
    if description:
        ann.setdefault("description", description)
    if url:
        ann.setdefault("source_url", url)
    return Alert(status=status, labels=lab, annotations=ann, startsAt=parse_time(starts_at), fingerprint=fingerprint)


def is_resolved(value: Any, extra: list[str] | None = None) -> bool:
    words = {"resolved", "ok", "closed", "close", "recovered", "recovery", "inactive", "normal", "0", "false",
             "success", "succeeded"}
    words |= {w.lower() for w in (extra or [])}
    return str(value).strip().lower() in words
