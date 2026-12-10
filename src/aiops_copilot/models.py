"""Core data models shared across the pipeline."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class Category(StrEnum):
    OOM = "oom"
    IMAGE_PULL = "image_pull"
    CONFIG_ERROR = "config_error"
    BAD_DEPLOY = "bad_deploy"
    PROBE_FAILURE = "probe_failure"
    DISK_FULL = "disk_full"
    DEPENDENCY = "dependency"
    # Layers beyond the pod: hypervisor and hosts, databases, the network.
    INFRASTRUCTURE = "infrastructure"
    DATABASE = "database"
    NETWORK = "network"
    UNKNOWN = "unknown"


class Alert(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime | None = None
    fingerprint: str | None = None

    @property
    def name(self) -> str:
        return self.labels.get("alertname", "unknown")


class Target(BaseModel):
    namespace: str | None = None
    pod: str | None = None
    container: str | None = None
    workload: str | None = None  # Deployment name
    # Targets outside Kubernetes (or below it), taken from alert labels.
    host: str | None = None  # node, ESXi/AHV host or Linux server
    vm: str | None = None  # virtual machine name in vCenter / Prism
    service: str | None = None  # application service name (traces, log search)
    database: str | None = None


class ContainerState(BaseModel):
    name: str
    image: str | None = None
    ready: bool = True
    restart_count: int = 0
    waiting_reason: str | None = None
    waiting_message: str | None = None
    last_terminated_reason: str | None = None
    last_exit_code: int | None = None
    memory_limit: str | None = None


class MetricSummary(BaseModel):
    name: str
    query: str
    last: float | None = None
    max: float | None = None
    min: float | None = None
    unit: str = ""


class LogTemplate(BaseModel):
    template: str
    count: int
    sample: str
    is_error: bool = False


class Change(BaseModel):
    at: datetime | None = None
    source: str  # "k8s-rollout" | "git"
    description: str
    image: str | None = None
    revision: str | None = None


class Finding(BaseModel):
    """A fact from a source other than the pod itself: hypervisor, database, network, traces, log search."""

    source: str  # vmware | nutanix | database | network | elasticsearch | graylog | tempo | jaeger | git
    kind: str  # becomes a Signal kind, e.g. host_disconnected, db_lock_waits, trace_downstream_errors
    detail: str
    weight: float = 0.6
    data: dict[str, Any] = Field(default_factory=dict)


class TraceSummary(BaseModel):
    """A few error traces condensed to what the model needs: which operation fails where."""

    source: str  # tempo | jaeger
    service: str
    operation: str
    error_spans: int = 0
    total: int = 0
    downstream: str | None = None  # the service where the error span sits, if not the alert's own
    sample: str = ""
    p95_ms: float | None = None


class IncidentContext(BaseModel):
    containers: list[ContainerState] = Field(default_factory=list)
    events: list[str] = Field(default_factory=list)
    log_lines: list[str] = Field(default_factory=list)
    log_templates: list[LogTemplate] = Field(default_factory=list)
    metrics: list[MetricSummary] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    traces: list[TraceSummary] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)  # collector failures, kept for transparency


class Signal(BaseModel):
    kind: str
    detail: str
    weight: float = 0.5  # 1.0 = unambiguous evidence
    source: str = "rules"  # which SignalProvider found it
    data: dict[str, Any] = Field(default_factory=dict)


class Remediation(BaseModel):
    kind: str = "none"  # gitops_patch | manual | none
    description: str = ""
    action: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


class RCAResult(BaseModel):
    category: Category = Category.UNKNOWN
    root_cause: str = ""
    confidence: float = 0.0
    evidence: list[str] = Field(default_factory=list)
    runbook_id: str | None = None
    remediation: Remediation = Field(default_factory=Remediation)
    source: str = "deterministic"  # deterministic | llm | llm+deterministic | cloud | cloud+deterministic
    notes: list[str] = Field(default_factory=list)
    # Evidence-based confidence (confidence.py), independent of what the model says about itself.
    evidence_score: float | None = None
    confidence_reasons: list[str] = Field(default_factory=list)
    # Local / cloud routing (routing.py).
    route: str = "local"  # local | local_only | cloud
    route_reason: str = ""
    second_opinion: dict[str, Any] | None = None
    # Escalation to a deep investigation engine such as HolmesGPT (pipeline._escalate).
    deep_investigation: dict[str, Any] | None = None
    # A verified resolution reused without asking any model (knowledge.py), or None.
    memory: dict[str, Any] | None = None
    # Similar past incidents given to the model as examples (RAG), most similar first.
    similar: list[dict[str, Any]] = Field(default_factory=list)
    # Who produced the final answer: {"name", "model", "kind": rules | memory | local | cloud}.
    answered_by: dict[str, str] = Field(default_factory=lambda: {"name": "rules", "model": "", "kind": "rules"})


class ActionRecord(BaseModel):
    kind: str  # notify | pull_request | dry_run_patch | skipped
    status: str
    detail: str = ""
    url: str | None = None
    diff: str | None = None


class ActionStep(BaseModel):
    """One step of an incident's action plan (docs/actions.md): a configured action with filled params."""

    id: str  # s1, s2, ... in plan order
    runbook_id: str | None = None
    action: str  # the configured action's name
    kind: str  # argocd_sync | flux_reconcile | ansible_job | ...
    params: dict[str, Any] = Field(default_factory=dict)
    # awaiting_approval | approved | running | succeeded | failed | rejected | skipped
    status: str = "awaiting_approval"
    auto: bool = False  # allow-listed at autonomy level 3: ran without waiting for a person
    decided_by: str | None = None
    decided_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    detail: str = ""
    url: str | None = None  # the run in the tool (workflow run, AWX job, pipeline)


class ModelCall(BaseModel):
    """One request to a model, successful or not, for latency and usage reporting."""

    name: str
    model: str
    kind: str  # local | cloud
    ok: bool
    ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None


class Incident(BaseModel):
    id: str
    created_at: datetime = Field(default_factory=utcnow)
    alert: Alert
    target: Target
    context: IncidentContext = Field(default_factory=IncidentContext)
    signals: list[Signal] = Field(default_factory=list)
    analysis: RCAResult = Field(default_factory=RCAResult)
    actions: list[ActionRecord] = Field(default_factory=list)
    # Collected texts that read like instructions to a model (preprocess/guard.py); non-empty = no automatic steps.
    injection: list[str] = Field(default_factory=list)
    # Actions from the runbook (autonomy level 2+), run in order after approval (docs/actions.md).
    action_plan: list[ActionStep] = Field(default_factory=list)
    timings_ms: dict[str, int] = Field(default_factory=dict)
    model_calls: list[ModelCall] = Field(default_factory=list)
    # When the webhook received the alert (the analysis may wait in the queue before it starts).
    received_at: datetime | None = None
    status: str = "open"  # open | acknowledged | resolved
    # Alert grouping (correlate.py): the group this incident leads and the alerts folded into it.
    group_id: str | None = None
    related_alerts: list[dict[str, Any]] = Field(default_factory=list)
    # Learned resolutions (knowledge.py): the signature this incident is known by.
    signature: str | None = None
    # Post-action verification (verify.py): {"status": watching|worked|failed, "applied_at", "until", ...}
    verification: dict[str, Any] | None = None
