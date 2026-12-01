"""Configuration loaded from a YAML file, with a few environment overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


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
    api_key_env: str = "AIOPS_CLOUD_API_KEY"
    timeout_s: float = 60.0
    structured_output: Literal["json_schema", "json_object"] = "json_schema"  # provider openai only
    # Ask the cloud only when min(final confidence, evidence score) is below this.
    min_local_confidence: float = 0.6
    # Incidents from these namespaces never leave the organisation.
    local_only_namespaces: list[str] = Field(default_factory=list)
    # Alert label that marks data classification; these values never leave the organisation.
    classification_label: str = "data_classification"
    local_only_classifications: list[str] = Field(default_factory=lambda: ["restricted", "confidential"])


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


class EnvironmentConfig(BaseModel):
    """Which environment this config describes. "live" turns on guardrails (see Settings._live_guardrails)."""

    name: str = "local"
    kind: Literal["lab", "live"] = "lab"
    # On a live environment these must be switched on explicitly, next to the setting they unlock.
    allow_pull_requests: bool = False
    allow_cloud: bool = False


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
    # 0 = analyse and notify only; 1 = may also open pull requests.
    # Executing changes directly (level 2+) is intentionally not implemented.
    autonomy_level: int = 0
    min_confidence: float = 0.6

    @field_validator("autonomy_level")
    @classmethod
    def _level(cls, v: int) -> int:
        if v not in (0, 1):
            raise ValueError("autonomy_level must be 0 (notify) or 1 (pull requests); level 2+ is not supported")
        return v


class ContextConfig(BaseModel):
    window_minutes: int = 30
    max_log_lines: int = 500
    # Character budget for the prompt context (~4 chars per token).
    budget_chars: int = 6000


# Third-party engines that exist today (docs/adr/0001-hybrid-engines.md). The roadmap adds to these.
SIGNAL_PROVIDERS = {"rules"}  # next: "k8sgpt"
INVESTIGATORS: set[str] = set()  # next: "holmesgpt"


class SignalsConfig(BaseModel):
    providers: list[str] = Field(default_factory=lambda: ["rules"])

    @field_validator("providers")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = set(v) - SIGNAL_PROVIDERS
        if unknown:
            raise ValueError(f"unknown signal providers {sorted(unknown)}; available: {sorted(SIGNAL_PROVIDERS)}")
        return v


class InvestigationConfig(BaseModel):
    """Deep investigation (escalation) after the local models and the optional cloud second opinion."""

    escalation: str | None = None  # e.g. "holmesgpt"
    # Escalate only when min(confidence, evidence score) is below this and no strong rule decided the case.
    escalate_below: float = 0.6

    @field_validator("escalation")
    @classmethod
    def _known(cls, v: str | None) -> str | None:
        if v is not None and v not in INVESTIGATORS:
            raise ValueError(f"unknown investigator {v!r}; available: {sorted(INVESTIGATORS) or 'none yet'}")
        return v


class NotifyConfig(BaseModel):
    webhook_url: str | None = None


class Settings(BaseModel):
    environment: EnvironmentConfig = Field(default_factory=EnvironmentConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    alert_source: AlertSourceConfig = Field(default_factory=AlertSourceConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    # More local models, tried in order when the one before fails or times out.
    local_llms: list[LLMConfig] = Field(default_factory=list)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    prometheus: PrometheusConfig = Field(default_factory=PrometheusConfig)
    loki: LokiConfig = Field(default_factory=LokiConfig)
    kubernetes: KubernetesConfig = Field(default_factory=KubernetesConfig)
    gitops: GitOpsConfig = Field(default_factory=GitOpsConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    signals: SignalsConfig = Field(default_factory=SignalsConfig)
    investigation: InvestigationConfig = Field(default_factory=InvestigationConfig)
    runbooks_dir: str = "runbooks"
    output_dir: str = "out"
    audit_path: str = "out/audit.jsonl"
    # SQLite file holding incidents, received alerts and operator feedback for the UI.
    store_path: str = "out/aiops.db"

    @model_validator(mode="after")
    def _live_guardrails(self) -> Settings:
        """A live environment is read-only unless the operator unlocks something on purpose, in the file."""
        if self.environment.kind != "live":
            return self
        env = self.environment.name
        if not self.gitops.dry_run and not self.environment.allow_pull_requests:
            raise ValueError(f"environment {env!r} is live: gitops.dry_run must stay true "
                             "unless environment.allow_pull_requests is true")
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
    return Settings.model_validate(data)
