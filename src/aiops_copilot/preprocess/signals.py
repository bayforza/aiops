"""Deterministic signal detection.

Rules run before the LLM, in milliseconds on any CPU. They give the model a
short list of facts to reason over, and they are the fallback answer when the
model is unavailable, slow or returns something unusable.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from ..models import Category, IncidentContext, RCAResult, Signal

_IMAGE_PULL = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName"}
_CONFIG = {"CreateContainerConfigError", "CreateContainerError"}

_LOG_RULES: list[tuple[str, re.Pattern[str], float]] = [
    ("disk_full", re.compile(r"no space left on device|disk (is )?full|ENOSPC", re.I), 0.9),
    ("config_error", re.compile(
        r"(missing|required).{0,40}(env|environment|variable|config)|"
        r"(env|environment variable|config(uration)?).{0,40}(not set|missing|not found|invalid)", re.I), 0.7),
    ("dependency_down", re.compile(
        r"connection refused|ECONNREFUSED|could not connect|connect(ion)? timed? ?out|"
        r"no such host|name or service not known|dial tcp", re.I), 0.6),
    ("app_error", re.compile(r"\bpanic\b|Traceback \(most recent call last\)|Unhandled exception|"
                             r"\bFATAL\b|segmentation fault", re.I), 0.5),
]

_EVENT_RULES: list[tuple[str, re.Pattern[str], float]] = [
    ("oom_killed", re.compile(r"OOMKill", re.I), 1.0),
    ("probe_failure", re.compile(r"(Readiness|Liveness|Startup) probe failed", re.I), 0.7),
    ("disk_full", re.compile(r"DiskPressure|ephemeral-storage|evicted.*storage", re.I), 0.8),
    ("image_pull", re.compile(r"Failed to pull image|ErrImagePull|ImagePullBackOff", re.I), 1.0),
]


def _add(signals: dict[str, Signal], kind: str, detail: str, weight: float, **data) -> None:
    current = signals.get(kind)
    if current is None or weight > current.weight:
        signals[kind] = Signal(kind=kind, detail=detail[:300], weight=weight, data=data)


def detect_signals(ctx: IncidentContext, reference: datetime, window_minutes: int = 30) -> list[Signal]:
    s: dict[str, Signal] = {}

    for c in ctx.containers:
        if c.last_terminated_reason == "OOMKilled":
            _add(s, "oom_killed", f"container {c.name} last terminated OOMKilled "
                 f"(limit {c.memory_limit or '?'}, restarts {c.restart_count})", 1.0,
                 container=c.name, memory_limit=c.memory_limit)
        if c.waiting_reason in _IMAGE_PULL:
            _add(s, "image_pull", f"container {c.name} {c.waiting_reason}: {c.waiting_message or c.image}",
                 1.0, container=c.name, image=c.image)
        if c.waiting_reason in _CONFIG:
            _add(s, "config_error", f"container {c.name} {c.waiting_reason}: {c.waiting_message or ''}", 0.9,
                 container=c.name)
        if c.waiting_reason == "CrashLoopBackOff" or c.restart_count >= 3:
            _add(s, "crash_loop", f"container {c.name} restarting (restarts {c.restart_count}, "
                 f"last exit {c.last_exit_code})", 0.6, container=c.name)

    for ev in ctx.events:
        for kind, rx, w in _EVENT_RULES:
            if rx.search(ev):
                _add(s, kind, ev, w)

    for line in ctx.log_lines:
        for kind, rx, w in _LOG_RULES:
            if rx.search(line):
                _add(s, kind, f"log: {line.strip()}", w)

    for m in ctx.metrics:
        if m.name == "memory_usage_vs_limit" and m.max is not None and m.max >= 0.95:
            _add(s, "memory_near_limit", f"memory working set reached {m.max:.0%} of limit", 0.7)
        if m.name == "node_disk_used" and m.max is not None and m.max >= 0.9:
            _add(s, "disk_full", f"node filesystem {m.max:.0%} used", 0.8)

    # Facts from the hypervisor, databases, network, log search and traces arrive as findings.
    for f in ctx.findings:
        _add(s, f.kind, f"{f.source}: {f.detail}", f.weight, source=f.source, **f.data)
    for t in ctx.traces:
        if t.error_spans and t.downstream and t.downstream != t.service:
            _add(s, "trace_downstream_errors", f"{t.source}: {t.error_spans}/{t.total} traces of {t.service} "
                 f"{t.operation} fail in {t.downstream}: {t.sample}", 0.7, downstream=t.downstream)
        elif t.error_spans:
            _add(s, "trace_errors", f"{t.source}: {t.error_spans}/{t.total} traces of {t.service} {t.operation} "
                 f"have errors: {t.sample}", 0.5)

    rollouts = sorted(
        (c for c in ctx.changes if c.source == "k8s-rollout" and c.revision),
        key=lambda c: int(c.revision or 0),
    )
    if len(rollouts) >= 2:
        latest, previous = rollouts[-1], rollouts[-2]
        recent = latest.at is None or latest.at >= reference - timedelta(minutes=window_minutes)
        if recent and latest.image != previous.image:
            _add(s, "recent_rollout", f"revision {latest.revision} changed image {previous.image} -> "
                 f"{latest.image}", 0.6, previous_image=previous.image, new_image=latest.image)

    return sorted(s.values(), key=lambda x: -x.weight)


# Ordered: first rule that matches wins.
_RULES: list[tuple[Category, set[str], set[str]]] = [
    # category, all required signals, any-of signals (empty = none needed)
    (Category.IMAGE_PULL, {"image_pull"}, set()),
    (Category.OOM, {"oom_killed"}, set()),
    (Category.CONFIG_ERROR, {"config_error"}, set()),
    # A host or VM that is down explains a full datastore or anything else above it.
    (Category.INFRASTRUCTURE, {"host_disconnected"}, set()),
    (Category.INFRASTRUCTURE, {"vm_powered_off"}, set()),
    (Category.INFRASTRUCTURE, {"node_not_ready"}, set()),
    (Category.DISK_FULL, {"disk_full"}, set()),
    (Category.BAD_DEPLOY, {"crash_loop", "recent_rollout"}, set()),
    # A sync or deploy pipeline (Argo CD, Flux, CI) just before the crash, or a live state changed outside Git.
    (Category.BAD_DEPLOY, {"crash_loop", "recent_deploy"}, set()),
    (Category.BAD_DEPLOY, {"crash_loop", "gitops_out_of_sync"}, set()),
    (Category.DEPENDENCY, {"dependency_down"}, set()),
    (Category.OOM, {"memory_near_limit"}, {"crash_loop"}),
    # Below the pod: hypervisor alarms, databases, the network, failing dependencies seen in traces.
    (Category.INFRASTRUCTURE, {"hypervisor_alarm"}, set()),
    (Category.DATABASE, {"db_connections_exhausted"}, set()),
    (Category.DATABASE, {"db_lock_waits"}, set()),
    (Category.DATABASE, {"db_replication_lag"}, set()),
    (Category.DATABASE, {"db_long_queries"}, set()),
    (Category.NETWORK, {"dns_failures"}, set()),
    (Category.NETWORK, {"network_errors"}, set()),
    (Category.NETWORK, {"endpoint_unreachable"}, set()),
    (Category.NETWORK, {"tcp_retransmits"}, set()),
    (Category.DEPENDENCY, {"trace_downstream_errors"}, set()),
    (Category.PROBE_FAILURE, {"probe_failure"}, set()),
]

_SUMMARY_TR = {
    Category.IMAGE_PULL: "The container image cannot be pulled; the image name/tag or registry access is wrong.",
    Category.OOM: "The container exceeds its memory limit and is terminated with OOMKilled.",
    Category.CONFIG_ERROR: "The application cannot start: missing or invalid configuration (env/ConfigMap/Secret).",
    Category.DISK_FULL: "Disk space is exhausted; the application or node cannot write.",
    Category.BAD_DEPLOY: "The application crashes on the new image from the latest deploy; a change-induced failure.",
    Category.DEPENDENCY: "The application cannot reach a service it depends on (DB, API, DNS).",
    Category.PROBE_FAILURE: "Readiness/liveness probe failing; the application does not answer healthy in time.",
    Category.INFRASTRUCTURE: "The host or virtual machine under the workload is failing (hypervisor, node or VM).",
    Category.DATABASE: "The database is the bottleneck: connections exhausted, lock waits, replication lag or "
                       "long-running queries.",
    Category.NETWORK: "Network problem: DNS failures, interface errors, packet loss or an unreachable endpoint.",
    Category.UNKNOWN: "No definitive root-cause signal found; manual investigation needed.",
}


def deterministic_rca(signals: list[Signal]) -> RCAResult:
    kinds = {sig.kind for sig in signals}
    for category, required, any_of in _RULES:
        if required <= kinds and (not any_of or any_of & kinds):
            used = [sig for sig in signals if sig.kind in required | any_of]
            confidence = min(0.95, max(sig.weight for sig in used) * 0.9)
            return RCAResult(
                category=category,
                root_cause=_SUMMARY_TR[category],
                confidence=round(confidence, 2),
                evidence=[sig.detail for sig in used],
                source="deterministic",
            )
    return RCAResult(
        category=Category.UNKNOWN,
        root_cause=_SUMMARY_TR[Category.UNKNOWN],
        confidence=0.2,
        evidence=[sig.detail for sig in signals[:3]],
        source="deterministic",
    )
