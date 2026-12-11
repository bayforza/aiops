"""Configuration loaded from a YAML file, with a few environment overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class LLMConfig(BaseModel):
    enabled: bool = True
    # Label shown in the UI and statistics; defaults to the model name.
    name: str | None = None
    # Any OpenAI-compatible endpoint: Ollama, llama.cpp server, vLLM.
    base_url: str = "http://localhost:11434/v1"
    model: str = "qwen2.5:7b-instruct"
    api_key: str = "local"
    timeout_s: float = 180.0
    temperature: float = 0.1
    max_tokens: int = 800
    language: str = "en"
    # "json_schema": constrained decoding to the answer schema (Ollama >= 0.5, llama.cpp server, vLLM).
    # "json_object": plain JSON mode for servers without schema support.
    structured_output: Literal["json_schema", "json_object"] = "json_schema"


class CloudConfig(BaseModel):
    """Optional second opinion from a cloud model. Off by default; see routing.py."""

    enabled: bool = False
    # "openai": any OpenAI-compatible endpoint; "anthropic": Claude through the official SDK.
    provider: str = "openai"
    name: str | None = None  # label in the UI; defaults to the model name
    # Optional for provider "anthropic": low | medium | high | xhigh | max (unset = the model's default).
    effort: str | None = None
    # Any OpenAI-compatible endpoint the organisation has approved (in-country provider, Azure, ...).
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4.1-mini"
    # Env var holding the API key. null = the endpoint needs no key from the copilot, e.g. the LLM gateway,
    # which holds the cloud key itself (Helm: gateway.cloud.enabled).
    api_key_env: str | None = "AIOPS_CLOUD_API_KEY"
    timeout_s: float = 60.0
    structured_output: Literal["json_schema", "json_object"] = "json_schema"  # provider openai only
    # Ask the cloud only when min(final confidence, evidence score) is below this.
    min_local_confidence: float = 0.6
    # Incidents from these namespaces never leave the organisation.
    local_only_namespaces: list[str] = Field(default_factory=list)
    # Alert label that marks data classification; these values never leave the organisation.
    classification_label: str = "data_classification"
    local_only_classifications: list[str] = Field(default_factory=lambda: ["restricted", "confidential"])


class GatewayConfig(BaseModel):
    """The LLM gateway (Agentgateway) in front of the models, ADR 0008.

    Model traffic goes through it because llm.base_url (and local_llms, embeddings, cloud) point at it; this
    block only tells the copilot where its metrics are, for the per-model usage view on the Models page.
    The Helm chart fills it in when gateway.enabled.
    """

    enabled: bool = False
    url: str | None = None  # e.g. http://aiops-copilot-gateway.aiops.svc:4000 (shown in the UI)
    metrics_url: str | None = None  # Prometheus endpoint, e.g. http://...-gateway.aiops.svc:15020/metrics
    timeout_s: float = 5.0


class HttpAuth(BaseModel):
    """How to reach an HTTP source that is not on localhost (ingress, internal CA, auth proxy).

    Secrets are never written in the file: only the names of the environment variables holding them.
    """

    ca_file: str | None = None  # PEM bundle of the internal CA; unset = system trust store
    token_env: str | None = None  # bearer token read from this env var
    username: str | None = None  # basic auth
    password_env: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)  # e.g. X-Scope-OrgID for multi-tenant Loki


class PrometheusConfig(BaseModel):
    enabled: bool = True
    url: str = "http://localhost:9090"
    auth: HttpAuth = Field(default_factory=HttpAuth)
    # Extra label matchers added to every query, e.g. {cluster: dc01-ops-rke2-vmw} when Thanos or a
    # central Prometheus holds several clusters. Empty = no filter (a single-cluster Prometheus).
    labels: dict[str, str] = Field(default_factory=dict)


class LokiConfig(BaseModel):
    enabled: bool = True
    url: str = "http://localhost:3100"
    auth: HttpAuth = Field(default_factory=HttpAuth)


class AlertSourceConfig(BaseModel):
    """Where alerts come from.

    webhook: Alertmanager pushes to /webhook/alertmanager (the lab: kind reaches the Mac).
    poll: the copilot pulls active alerts from the Alertmanager API (a live cluster that cannot reach
    the workstation; nothing is changed in the cluster's Alertmanager configuration).
    """

    mode: Literal["webhook", "poll"] = "webhook"
    alertmanager_url: str = "http://localhost:9093"
    auth: HttpAuth = Field(default_factory=HttpAuth)
    interval_s: float = 30.0
    # Start small on a live cluster: only these namespaces (empty = all), never these.
    namespaces: list[str] = Field(default_factory=list)
    exclude_namespaces: list[str] = Field(default_factory=list)
    severities: list[str] = Field(default_factory=list)  # empty = all
    include_silenced: bool = False  # silenced or inhibited alerts are skipped by default


INPUT_KINDS = (
    "alertmanager", "grafana", "pagerduty", "opsgenie", "datadog", "dynatrace", "splunk", "zabbix",
    "elasticsearch", "opensearch", "azure_monitor", "cloudwatch", "gcp_monitoring", "generic", "email",
)


class EmailRule(BaseModel):
    """One way to read an alert out of an e-mail: regexes with named groups become labels."""

    subject: str | None = None  # regex on the subject, e.g. "^\\[(?P<severity>\\w+)\\] (?P<alertname>.+)"
    body: str | None = None  # regex on the plain-text body (searched, not matched from the start)
    from_: str | None = Field(None, alias="from")  # only mails whose From contains this
    # A subject matching this marks the mail as a recovery ("resolved") for the same alert.
    resolved_subject: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)  # constant labels added to every match

    model_config = {"populate_by_name": True}


class ImapConfig(BaseModel):
    host: str = "localhost"
    port: int = 993
    username: str = ""
    password_env: str = "AIOPS_IMAP_PASSWORD"
    folder: str = "INBOX"
    ssl: bool = True
    # Read mails are marked \\Seen; only unseen mails are read on the next poll.
    mark_seen: bool = True


class InputConfig(BaseModel):
    """One alert source (docs/inputs.md). Push sources post to /webhook/<name>; poll sources are read."""

    name: str
    kind: str
    enabled: bool = True
    mode: Literal["webhook", "poll"] = "webhook"  # email is always polled
    # Push: the shared secret the sender puts in "Authorization: Bearer ..." (or ?token= when the tool
    # cannot set headers). Unset = auth.webhook_token_env, and open when that is unset too (a lab).
    token_env: str | None = None
    # Push: HMAC signing secret where the tool signs its requests (PagerDuty v3 webhooks).
    signing_secret_env: str | None = None
    # Poll: the tool's API.
    url: str | None = None
    auth: HttpAuth = Field(default_factory=HttpAuth)
    interval_s: float = 30.0
    index: str | None = None  # elasticsearch/opensearch poll: the alerts index
    query: dict = Field(default_factory=dict)  # extra filter for poll sources (kind-specific)
    # Generic mapping (kind generic, or overriding a preset): target field -> "$.json.path" or a constant.
    items: str | None = None  # path to a list when one request carries several alerts
    mapping: dict[str, str] = Field(default_factory=dict)
    resolved_values: list[str] = Field(default_factory=list)  # status values that mean "cleared"
    severity_map: dict[str, str] = Field(default_factory=dict)  # tool severity -> critical|warning|info
    labels: dict[str, str] = Field(default_factory=dict)  # constant labels added to every alert
    # E-mail.
    imap: ImapConfig | None = None
    rules: list[EmailRule] = Field(default_factory=list)
    # Filters (all sources): start small on a live cluster.
    namespaces: list[str] = Field(default_factory=list)
    exclude_namespaces: list[str] = Field(default_factory=list)
    severities: list[str] = Field(default_factory=list)  # after normalisation: critical|warning|info
    include_silenced: bool = False  # alertmanager poll only

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        import re  # noqa: PLC0415

        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", v):
            raise ValueError(f"input name {v!r}: lowercase letters, digits, - and _ (it becomes /webhook/<name>)")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in INPUT_KINDS:
            raise ValueError(f"unknown input kind {v!r}; available: {', '.join(INPUT_KINDS)}")
        return v


class EnvironmentConfig(BaseModel):
    """Which environment this config describes. "live" turns on guardrails (see Settings._live_guardrails)."""

    name: str = "local"
    kind: Literal["lab", "live"] = "lab"
    # On a live environment these must be switched on explicitly, next to the setting they unlock.
    allow_pull_requests: bool = False
    allow_cloud: bool = False
    allow_actions: bool = False  # autonomy_level 2+: run configured actions after an operator approves
    allow_auto_actions: bool = False  # autonomy_level 3: run allow-listed actions without waiting


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080


class KubernetesConfig(BaseModel):
    enabled: bool = True
    # true when the copilot runs as a pod: the pod's ServiceAccount is used and kubeconfig/context are ignored.
    in_cluster: bool = False
    kubeconfig: str | None = None
    context: str | None = None


class GitOpsConfig(BaseModel):
    # Local clone of the GitOps repository the copilot proposes changes to.
    repo_path: str = "."
    manifests_dir: str = "gitops/apps"
    github_repo: str = "bayforza/aiops"
    base_branch: str = "main"
    dry_run: bool = True
    token_env: str = "GITHUB_TOKEN"
    remote: str = "origin"


class PolicyConfig(BaseModel):
    # 0 = analyse and notify only; 1 = may also open pull requests; 2 = may run the runbook's actions after an
    # operator approves them in the UI; 3 = as 2, and allow-listed runbook + action pairs run without waiting
    # (docs/actions.md, docs/adr/0007-integrations.md).
    autonomy_level: int = 0
    min_confidence: float = 0.6
    # Level 3: "<runbook id>:<action name>" pairs that run without approval ("<runbook id>:*" = all its steps).
    auto_approve: list[str] = Field(default_factory=list)
    # Who may approve or reject actions: operator or admin.
    approver_role: Literal["operator", "admin"] = "operator"
    # Start the verification window when every step of an action plan succeeded.
    verify_after_actions: bool = True

    @field_validator("autonomy_level")
    @classmethod
    def _level(cls, v: int) -> int:
        if v not in (0, 1, 2, 3):
            raise ValueError("autonomy_level must be 0 (notify), 1 (pull requests), 2 (approved actions) "
                             "or 3 (allow-listed actions run without approval)")
        return v


# --- Actions (docs/actions.md): changes go through the organisation's delivery systems ---

ACTION_KINDS = ("argocd_sync", "flux_reconcile", "ansible_job", "github_workflow", "gitlab_pipeline",
                "jenkins_job", "azure_devops_pipeline", "webhook")


class ActionConfig(BaseModel):
    """One action a runbook step can name. `params` are filled from the incident ({{ target.workload }})
    and may be overridden per runbook step. Credentials are separate from the read-only collector ones."""

    name: str
    kind: str
    enabled: bool = True
    url: str | None = None  # the tool's API (Argo CD, AWX, GitLab, Jenkins, Azure DevOps org URL, webhook)
    token_env: str | None = None  # bearer token / PAT / trigger token, by kind
    auth: HttpAuth = Field(default_factory=HttpAuth)  # CA, basic auth (Jenkins user + API token), headers
    params: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float = 30.0
    # flux_reconcile: kubeconfig with the narrow write role; unset = the pod's ServiceAccount / kubernetes.*.
    kubeconfig: str | None = None
    context: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        import re  # noqa: PLC0415

        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", v):
            raise ValueError(f"action name {v!r}: lowercase letters, digits, - and _")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in ACTION_KINDS:
            raise ValueError(f"action kind {v!r}: one of {', '.join(ACTION_KINDS)}")
        return v


class ContextConfig(BaseModel):
    window_minutes: int = 30
    max_log_lines: int = 500
    # Character budget for the prompt context (~4 chars per token).
    budget_chars: int = 6000


# Third-party engines that exist today (docs/adr/0001-hybrid-engines.md). The roadmap adds to these.
SIGNAL_PROVIDERS = {"rules", "k8sgpt"}
INVESTIGATORS: set[str] = {"holmesgpt"}


class K8sGPTConfig(BaseModel):
    """`k8sgpt analyze --output json` as a signal provider (providers/k8sgpt.py). Never runs with --explain."""
    binary: str = "k8sgpt"
    # k8sgpt analyzers to run; empty = k8sgpt's defaults.
    filters: list[str] = Field(default_factory=lambda: ["Pod", "Deployment", "ReplicaSet", "Service",
                                                        "PersistentVolumeClaim", "Node", "Ingress"])
    timeout_s: float = 25.0  # the pipeline stops any provider after 30 s
    # Texts that match none of our signal kinds are passed to the model as one k8sgpt_finding (at most this many).
    max_unmapped: int = 5


class SignalsConfig(BaseModel):
    providers: list[str] = Field(default_factory=lambda: ["rules"])
    k8sgpt: K8sGPTConfig = Field(default_factory=K8sGPTConfig)

    @field_validator("providers")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = set(v) - SIGNAL_PROVIDERS
        if unknown:
            raise ValueError(f"unknown signal providers {sorted(unknown)}; available: {sorted(SIGNAL_PROVIDERS)}")
        return v


class HolmesGPTConfig(BaseModel):
    """A HolmesGPT server (docs/holmesgpt.md). It runs its own read-only tool calls; we keep the decision."""

    url: str = "http://holmes-holmes.aiops.svc:80"
    api_key_env: str | None = "AIOPS_HOLMES_API_KEY"
    # Names from HolmesGPT's modelList. The local model is tried first.
    model: str = "local"
    # Optional second HolmesGPT model outside the organisation (e.g. Claude). Used only when cloud.enabled,
    # the incident is not local-only, and the local investigation stayed uncertain.
    cloud_model: str | None = None
    timeout_s: float = 300.0


class InvestigationConfig(BaseModel):
    """Deep investigation (escalation) after the local models and the optional cloud second opinion."""

    escalation: str | None = None  # "holmesgpt"
    # Escalate only when min(confidence, evidence score) is below this and no strong rule decided the case.
    escalate_below: float = 0.6
    holmesgpt: HolmesGPTConfig = Field(default_factory=HolmesGPTConfig)

    @field_validator("escalation")
    @classmethod
    def _known(cls, v: str | None) -> str | None:
        if v is not None and v not in INVESTIGATORS:
            raise ValueError(f"unknown investigator {v!r}; available: {sorted(INVESTIGATORS) or 'none yet'}")
        return v


class NotifyConfig(BaseModel):
    # Older single-channel setting: a Slack-compatible incoming webhook. Used only while `notifications`
    # is empty, as one slack channel that gets every incident (docs/notifications.md).
    webhook_url: str | None = None
    # The copilot UI as people reach it (ingress URL); notifications link to the incident when set.
    ui_url: str | None = None


# --- Notification channels (docs/notifications.md, docs/adr/0007-integrations.md) ---

NOTIFY_KINDS = ("slack", "teams", "teams_bot", "email", "grafana_irm", "pagerduty", "opsgenie", "webhook",
                "jira", "servicenow")
NOTIFY_EVENTS = (
    "incident.opened", "incident.resolved",
    "action.awaiting_approval", "action.succeeded", "action.failed",
    "verification.worked", "verification.failed",
)


class SmtpConfig(BaseModel):
    """SMTP relay for the email channel."""

    model_config = ConfigDict(populate_by_name=True)

    host: str = "localhost"
    port: int = 587
    starttls: bool = True  # STARTTLS on a plain connection (port 587)
    ssl: bool = False  # implicit TLS (port 465)
    username: str | None = None
    password_env: str | None = None
    from_: str = Field("aiops-copilot@localhost", alias="from")
    to: list[str] = Field(default_factory=list)


class TicketConfig(BaseModel):
    """jira and servicenow channels: one ticket per incident (group), found again by the incident's dedup key."""

    project: str | None = None  # jira: project key, e.g. OPS
    issue_type: str = "Task"  # jira
    labels: list[str] = Field(default_factory=list)  # jira: added to the copilot's own labels
    # jira: the transition that closes the issue on incident.resolved / verification.worked (e.g. "Done");
    # empty = only a comment.
    resolve_transition: str | None = None
    table: str = "incident"  # servicenow
    # Extra fields for the new ticket, with {{ path }} placeholders like webhook templates
    # (jira: {"priority": {"name": "High"}}; servicenow: {"assignment_group": "Platform Ops"}).
    fields: dict[str, Any] = Field(default_factory=dict)
    # servicenow: what resolving sets. close_code values differ between instances: check yours.
    resolve_fields: dict[str, Any] = Field(default_factory=lambda: {
        "state": "6", "close_code": "Solution provided", "close_notes": "{{ text }}"})


class TeamsBotConfig(BaseModel):
    """teams_bot: an Azure Bot registration (docs/notifications.md#teams-bot). The client secret goes in the
    channel's token_env, the Teams channel id ("19:...@thread.tacv2") in its channel field."""

    app_id: str | None = None  # the bot's Microsoft App ID
    tenant_id: str | None = None  # your Entra tenant; clicks from other tenants are refused
    # Where Teams accepts bot messages; the bot also learns it from each incoming click.
    service_url: str = "https://smba.trafficmanager.net/teams/"


class NotificationConfig(BaseModel):
    """One notification channel: where it goes, which events it gets, and for which incidents."""

    name: str
    kind: str
    enabled: bool = True
    events: list[str] = Field(default_factory=lambda: list(NOTIFY_EVENTS))
    # Endpoint. Where the URL itself is the secret (Slack and Teams incoming webhooks, the Grafana IRM
    # integration URL) put it in an environment variable and name it in url_env.
    url: str | None = None
    url_env: str | None = None
    # Slack bot token (chat.postMessage), PagerDuty routing key, Opsgenie / JSM API key.
    token_env: str | None = None
    channel: str | None = None  # slack with token_env: the channel to post to
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)  # email
    ticket: TicketConfig = Field(default_factory=TicketConfig)  # jira, servicenow
    auth: HttpAuth = Field(default_factory=HttpAuth)  # webhook: CA, bearer token, basic auth, headers
    # webhook: the JSON body, with {{ path }} placeholders (docs/notifications.md); unset = the default body.
    template: Any = None
    # Filters: empty = everything. severity is critical|warning|info after input normalisation.
    severities: list[str] = Field(default_factory=list)
    namespaces: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)  # input names (aiops_source)
    categories: list[str] = Field(default_factory=list)  # RCA categories, e.g. oom, bad_deploy
    min_confidence: float = 0.0  # incident.opened only: skip analyses below this confidence
    # Buttons in the message (docs/notifications.md#buttons). slack: rate the root cause and mark the fix
    # applied right in Slack; needs the Slack app's signing secret in signing_secret_env and the app's
    # Interactivity request URL set to <ui_url>/slack/interactions. teams: links that open the incident with
    # the rating or the "fix applied" box (a Workflows webhook cannot take button clicks back).
    interactive: bool = False
    signing_secret_env: str | None = None
    bot: TeamsBotConfig = Field(default_factory=TeamsBotConfig)  # teams_bot

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        import re  # noqa: PLC0415

        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", v):
            raise ValueError(f"notification name {v!r}: lowercase letters, digits, - and _")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in NOTIFY_KINDS:
            raise ValueError(f"notification kind {v!r}: one of {', '.join(NOTIFY_KINDS)}")
        return v

    @field_validator("events")
    @classmethod
    def _events(cls, v: list[str]) -> list[str]:
        bad = [e for e in v if e not in NOTIFY_EVENTS and e != "*"]
        if bad:
            raise ValueError(f"notification events {bad}: known events are {', '.join(NOTIFY_EVENTS)}")
        return list(NOTIFY_EVENTS) if "*" in v else v

    @model_validator(mode="after")
    def _ticket(self) -> NotificationConfig:
        if self.kind in ("jira", "servicenow") and not (self.url or self.url_env):
            raise ValueError(f"notification {self.name}: {self.kind} needs url (the instance base URL)")
        if self.kind == "jira" and not self.ticket.project:
            raise ValueError(f"notification {self.name}: jira needs ticket.project")
        return self

    @model_validator(mode="after")
    def _interactive(self) -> NotificationConfig:
        if self.interactive and self.kind == "slack" and not self.signing_secret_env:
            raise ValueError(f"notification {self.name}: interactive slack buttons need signing_secret_env")
        if self.kind == "teams_bot" and not (self.bot.app_id and self.bot.tenant_id and self.token_env
                                             and self.channel):
            raise ValueError(f"notification {self.name}: teams_bot needs bot.app_id, bot.tenant_id, token_env "
                             "(the client secret) and channel (the Teams channel id)")
        return self


# --- Sources beyond Kubernetes, Prometheus and Loki (docs/sources.md). All read-only, all off by default. ---


class VMwareConfig(BaseModel):
    """vCenter REST API (vSphere Automation API, vCenter 7.0U2+). Use a read-only vCenter role."""

    enabled: bool = False
    url: str = "https://vcenter.example.local"
    username: str | None = None
    password_env: str = "AIOPS_VMWARE_PASSWORD"
    ca_file: str | None = None
    verify_tls: bool = True
    # A datastore above this used fraction becomes a disk_full finding.
    datastore_used_threshold: float = 0.9


class NutanixConfig(BaseModel):
    """Prism Central v3 API (VMs, hosts) and Prism Element v2 alerts. Use a viewer account."""

    enabled: bool = False
    url: str = "https://prism.example.local:9440"
    username: str | None = None
    password_env: str = "AIOPS_NUTANIX_PASSWORD"
    ca_file: str | None = None
    verify_tls: bool = True


class DatabaseTarget(BaseModel):
    """One database the copilot may inspect with read-only catalog queries (no table data is read)."""

    name: str  # matched against the alert's database / datname / db label, or the workload name
    engine: Literal["postgresql", "mysql"] = "postgresql"
    # DSN without the password, e.g. "host=pg.db port=5432 dbname=postgres user=aiops_ro".
    dsn: str
    password_env: str | None = None
    workloads: list[str] = Field(default_factory=list)  # applications that depend on this database


class DatabaseConfig(BaseModel):
    enabled: bool = False
    targets: list[DatabaseTarget] = Field(default_factory=list)
    long_query_seconds: int = 60
    connection_usage_threshold: float = 0.85
    replication_lag_seconds: int = 30


class NetworkConfig(BaseModel):
    """Network checks from Prometheus metrics (node_exporter, blackbox_exporter, CoreDNS, cilium/calico)."""

    enabled: bool = False
    error_rate_threshold: float = 1.0  # interface errors+drops per second on the target's node
    retransmit_ratio_threshold: float = 0.02  # TCP retransmitted / sent segments
    dns_servfail_ratio_threshold: float = 0.05


class LogSearchConfig(BaseModel):
    """Elasticsearch, OpenSearch or Graylog as a log source, next to or instead of Loki."""

    enabled: bool = False
    kind: Literal["elasticsearch", "opensearch", "graylog"] = "elasticsearch"
    url: str = "http://localhost:9200"
    auth: HttpAuth = Field(default_factory=HttpAuth)
    index: str = "logs-*"  # Elasticsearch/OpenSearch index pattern; Graylog: stream id (empty = all)
    time_field: str = "@timestamp"
    message_field: str = "message"
    # Field names for the alert's target, tried in order; values come from the alert.
    namespace_fields: list[str] = Field(default_factory=lambda: ["kubernetes.namespace_name",
                                                                 "kubernetes.namespace", "namespace"])
    workload_fields: list[str] = Field(default_factory=lambda: ["kubernetes.labels.app",
                                                                "kubernetes.pod_name", "service.name", "app"])
    host_fields: list[str] = Field(default_factory=lambda: ["host.name", "hostname", "source"])
    max_lines: int = 500


class TracingConfig(BaseModel):
    """Grafana Tempo or Jaeger: error traces of the alert's service in the analysis window."""

    enabled: bool = False
    kind: Literal["tempo", "jaeger"] = "tempo"
    url: str = "http://localhost:3200"
    auth: HttpAuth = Field(default_factory=HttpAuth)
    limit: int = 20


class GitRepo(BaseModel):
    """A remote repository whose recent commits are shown as changes (application or infrastructure code)."""

    kind: Literal["github", "gitlab"] = "github"
    repo: str  # owner/name (GitHub) or group/project (GitLab)
    url: str | None = None  # API base for GitHub Enterprise / self-hosted GitLab
    token_env: str | None = None
    workloads: list[str] = Field(default_factory=list)  # empty = shown for every incident
    branch: str | None = None


class GitSourcesConfig(BaseModel):
    repos: list[GitRepo] = Field(default_factory=list)


# --- More read-only sources as one list (docs/collectors.md). The blocks above keep working. ---

COLLECTOR_KINDS = ("argocd", "flux", "splunk", "datadog", "dynatrace", "github_actions", "gitlab_ci", "jenkins",
                   "azure_devops")


class CollectorConfig(BaseModel):
    """One external read-only source. `params` are filled from the incident ({{ target.workload }}), so one
    entry serves every incident; a param that comes out empty skips the source for that incident."""

    name: str
    kind: str
    enabled: bool = True
    url: str | None = None
    token_env: str | None = None  # read-only token (Argo CD account, Splunk, Dynatrace Api-Token, CI PAT)
    app_key_env: str | None = None  # datadog: the application key (token_env holds the API key)
    auth: HttpAuth = Field(default_factory=HttpAuth)
    params: dict[str, Any] = Field(default_factory=dict)
    lookback_minutes: int = 180  # changes (syncs, pipeline runs): how far before the alert to look
    max_lines: int = 200  # logs
    timeout_s: float = 20.0
    # Only for incidents in these namespaces / of these workloads; empty = all.
    namespaces: list[str] = Field(default_factory=list)
    workloads: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        import re  # noqa: PLC0415

        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", v):
            raise ValueError(f"collector name {v!r}: lowercase letters, digits, - and _")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in COLLECTOR_KINDS:
            raise ValueError(f"collector kind {v!r}: one of {', '.join(COLLECTOR_KINDS)}")
        return v


# --- Noise reduction, learning and verification (docs/adr/0005-learn-from-verified-fixes.md). ---


class CorrelationConfig(BaseModel):
    """Alert grouping: alerts about the same problem in a short window become one incident, analysed once."""

    enabled: bool = True
    window_minutes: int = 15
    # Label sets tried in order; the first one fully present in an alert is its group key. "workload" is
    # derived from the pod name when the alert has no deployment label.
    group_by: list[list[str]] = Field(default_factory=lambda: [
        ["namespace", "workload"], ["vm"], ["host"], ["service"], ["instance"], ["namespace", "alertname"]])
    # Alerts sharing one of these labels with an open group join it (e.g. every pod on a failing node).
    topology_labels: list[str] = Field(default_factory=lambda: ["node", "host", "esxi_host", "datastore"])
    # More than this many new groups in the window that share a topology label: one storm incident.
    storm_threshold: int = 10


class EmbeddingConfig(BaseModel):
    """Embeddings for similar-incident search. "hashing" needs no model; "openai" is any OpenAI-compatible
    /v1/embeddings endpoint, e.g. Ollama with bge-m3 or nomic-embed-text."""

    provider: Literal["hashing", "openai"] = "hashing"
    base_url: str = "http://localhost:11434/v1"
    model: str = "bge-m3"
    api_key: str = "local"
    dimensions: int = 384  # used by the hashing embedder and for the pgvector column
    timeout_s: float = 30.0


class KnowledgeConfig(BaseModel):
    """Learned resolutions and RAG over verified incidents."""

    enabled: bool = True
    # sqlite: vectors next to the incidents (single pod). pgvector: PostgreSQL with the vector extension.
    backend: Literal["sqlite", "pgvector"] = "sqlite"
    postgres_dsn_env: str = "AIOPS_POSTGRES_DSN"
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    # Answer from memory, without any model, after this many verified successes and at this success rate.
    min_verified: int = 2
    min_success_rate: float = 0.8
    # A similar (not identical) verified incident is reused from memory above this cosine similarity.
    reuse_similarity: float = 0.95
    # Similar incidents given to the model as examples.
    few_shot: int = 3
    min_similarity: float = 0.6
    # An operator's "correct" root-cause rating counts as a success, like a verified fix.
    learn_from_ratings: bool = True


class VerificationConfig(BaseModel):
    """After a fix is applied, watch for this long; no recurrence and the alert resolved = "worked"."""

    enabled: bool = True
    window_hours: float = 24.0
    check_interval_s: float = 300.0
    # The original alert must be resolved by the end of the window.
    require_resolved: bool = True
    # Start the window automatically when the copilot's GitHub pull request is merged.
    detect_merged_prs: bool = True


class LocalUser(BaseModel):
    username: str
    # aiops-copilot hash-password prints this; never the clear-text password.
    password_hash: str
    role: Literal["viewer", "operator", "admin"] = "operator"


class LDAPConfig(BaseModel):
    """LDAP or Active Directory login. Users bind with their own password; groups map to roles."""

    enabled: bool = False
    url: str = "ldaps://dc01.example.local:636"
    start_tls: bool = False
    ca_file: str | None = None
    # Service account used to find the user's DN; leave empty to bind directly with user_dn_template.
    bind_dn: str | None = None
    bind_password_env: str = "AIOPS_LDAP_BIND_PASSWORD"
    user_base_dn: str = "DC=example,DC=local"
    # Active Directory: (sAMAccountName={username}); OpenLDAP: (uid={username}).
    user_filter: str = "(sAMAccountName={username})"
    user_dn_template: str | None = None  # e.g. "{username}@example.local" for AD UPN binds
    group_attribute: str = "memberOf"
    # Group DN (or CN) -> role. A user in none of these groups cannot log in unless default_role is set.
    group_roles: dict[str, Literal["viewer", "operator", "admin"]] = Field(default_factory=dict)
    default_role: Literal["viewer", "operator", "admin"] | None = None


class AuthConfig(BaseModel):
    """Login for the UI and API. Off in the lab by default; required on a live environment."""

    enabled: bool = False
    session_secret_env: str = "AIOPS_SESSION_SECRET"
    session_hours: float = 8.0
    users: list[LocalUser] = Field(default_factory=list)
    ldap: LDAPConfig = Field(default_factory=LDAPConfig)
    # Bearer token Alertmanager sends to /webhook/alertmanager (http_config.authorization). Unset = open.
    webhook_token_env: str | None = None
    secure_cookies: bool = True  # set false only for plain-http lab access


class Settings(BaseModel):
    environment: EnvironmentConfig = Field(default_factory=EnvironmentConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    alert_source: AlertSourceConfig = Field(default_factory=AlertSourceConfig)
    # Alert sources (docs/inputs.md). Empty = one Alertmanager source built from alert_source above.
    inputs: list[InputConfig] = Field(default_factory=list)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    # More local models, tried in order when the one before fails or times out.
    local_llms: list[LLMConfig] = Field(default_factory=list)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    # LLM gateway in front of the models (ADR 0008); per-model usage from its metrics.
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    prometheus: PrometheusConfig = Field(default_factory=PrometheusConfig)
    loki: LokiConfig = Field(default_factory=LokiConfig)
    kubernetes: KubernetesConfig = Field(default_factory=KubernetesConfig)
    gitops: GitOpsConfig = Field(default_factory=GitOpsConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    # More read-only sources: GitOps history, Splunk / Datadog / Dynatrace, CI/CD runs (docs/collectors.md).
    collectors: list[CollectorConfig] = Field(default_factory=list)
    # Actions runbook steps can run at autonomy_level 2+ (docs/actions.md).
    actions: list[ActionConfig] = Field(default_factory=list)
    # Notification channels (docs/notifications.md). Empty = notify.webhook_url as one slack channel.
    notifications: list[NotificationConfig] = Field(default_factory=list)
    signals: SignalsConfig = Field(default_factory=SignalsConfig)
    investigation: InvestigationConfig = Field(default_factory=InvestigationConfig)
    vmware: VMwareConfig = Field(default_factory=VMwareConfig)
    nutanix: NutanixConfig = Field(default_factory=NutanixConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    log_search: LogSearchConfig = Field(default_factory=LogSearchConfig)
    tracing: TracingConfig = Field(default_factory=TracingConfig)
    git: GitSourcesConfig = Field(default_factory=GitSourcesConfig)
    correlation: CorrelationConfig = Field(default_factory=CorrelationConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    runbooks_dir: str = "runbooks"
    # More runbook directories read after runbooks_dir; a runbook with the same id replaces the shipped one
    # (the chart's extraRunbooks ConfigMap).
    extra_runbooks_dirs: list[str] = Field(default_factory=list)
    output_dir: str = "out"
    audit_path: str = "out/audit.jsonl"
    # SQLite file holding incidents, received alerts and operator feedback for the UI.
    store_path: str = "out/aiops.db"

    @model_validator(mode="after")
    def _unique_inputs(self) -> Settings:
        names = [i.name for i in self.inputs]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"inputs: duplicate names {dup} (each name is its own /webhook/<name>)")
        return self

    @model_validator(mode="after")
    def _unique_notifications(self) -> Settings:
        for what, items in (("notifications", self.notifications), ("actions", self.actions),
                            ("collectors", self.collectors)):
            names = [n.name for n in items]
            dup = sorted({n for n in names if names.count(n) > 1})
            if dup:
                raise ValueError(f"{what}: duplicate names {dup}")
        return self

    def effective_notifications(self) -> list[NotificationConfig]:
        """The configured channels, or one slack channel from notify.webhook_url (older configs)."""
        if self.notifications:
            return [n for n in self.notifications if n.enabled]
        if self.notify.webhook_url:
            return [NotificationConfig(name="default", kind="slack", url=self.notify.webhook_url,
                                       events=["incident.opened"])]
        return []

    def effective_inputs(self) -> list[InputConfig]:
        """The configured inputs, or the single Alertmanager source alert_source describes (older configs)."""
        if self.inputs:
            return [i for i in self.inputs if i.enabled]
        a = self.alert_source
        return [InputConfig(name="alertmanager", kind="alertmanager", mode=a.mode, url=a.alertmanager_url,
                            auth=a.auth, interval_s=a.interval_s, namespaces=a.namespaces,
                            exclude_namespaces=a.exclude_namespaces, severities=a.severities,
                            include_silenced=a.include_silenced)]

    @model_validator(mode="after")
    def _live_guardrails(self) -> Settings:
        """A live environment is read-only unless the operator unlocks something on purpose, in the file."""
        if self.environment.kind != "live":
            return self
        env = self.environment.name
        if not self.gitops.dry_run and not self.environment.allow_pull_requests:
            raise ValueError(f"environment {env!r} is live: gitops.dry_run must stay true "
                             "unless environment.allow_pull_requests is true")
        if self.policy.autonomy_level >= 2 and not self.environment.allow_actions:
            raise ValueError(f"environment {env!r} is live: autonomy_level 2+ needs environment.allow_actions")
        if self.policy.autonomy_level >= 3 and not self.environment.allow_auto_actions:
            raise ValueError(f"environment {env!r} is live: autonomy_level 3 needs environment.allow_auto_actions")
        if self.cloud.enabled and not self.environment.allow_cloud:
            raise ValueError(f"environment {env!r} is live: cloud.enabled needs environment.allow_cloud")
        if self.kubernetes.enabled and not self.kubernetes.in_cluster and not self.kubernetes.context:
            raise ValueError(f"environment {env!r} is live: pin kubernetes.context so a kubectl context "
                             "switch on the workstation can never point the copilot at another cluster")
        return self


_ENV_OVERRIDES = {
    "AIOPS_LLM_BASE_URL": ("llm", "base_url"),
    "AIOPS_LLM_MODEL": ("llm", "model"),
    "AIOPS_CLOUD_ENABLED": ("cloud", "enabled"),
    "AIOPS_GATEWAY_URL": ("gateway", "url"),
    "AIOPS_GATEWAY_METRICS_URL": ("gateway", "metrics_url"),
    "AIOPS_PROMETHEUS_URL": ("prometheus", "url"),
    "AIOPS_LOKI_URL": ("loki", "url"),
    "AIOPS_AUTONOMY_LEVEL": ("policy", "autonomy_level"),
    "AIOPS_GITOPS_DRY_RUN": ("gitops", "dry_run"),
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value  # lists and scalars replace, they are not appended
    return out


def read_layered(path: str | os.PathLike, _seen: tuple[Path, ...] = ()) -> dict:
    """Read a YAML config; `extends: other.yaml` (relative to this file) is loaded first and overridden."""
    p = Path(path).resolve()
    if p in _seen:
        raise ValueError(f"config extends loop: {' -> '.join(str(x) for x in (*_seen, p))}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    parent = data.pop("extends", None)
    if parent:
        data = _deep_merge(read_layered(p.parent / parent, (*_seen, p)), data)
    return data


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    data: dict = {}
    path = path or os.environ.get("AIOPS_CONFIG")
    if path and not Path(path).exists():
        raise FileNotFoundError(f"config file not found: {path}")
    if path:
        data = read_layered(path)
    for env, (section, key) in _ENV_OVERRIDES.items():
        if env in os.environ:
            data.setdefault(section, {})[key] = os.environ[env]
    if os.environ.get("AIOPS_GATEWAY_METRICS_URL"):
        data["gateway"].setdefault("enabled", True)  # naming the gateway's metrics turns the usage view on
    return Settings.model_validate(data)
