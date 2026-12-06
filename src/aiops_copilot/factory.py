"""Wire a Pipeline from Settings."""

from __future__ import annotations

import logging
import os

from .actions import GitOpsActor
from .audit import AuditLog
from .collectors import GitChangesCollector, KubernetesCollector, LokiCollector, PrometheusCollector
from .config import CloudConfig, LLMConfig, Settings
from .httpclient import build_client
from .llm import ClaudeClient, LLMClient
from .notify import Notifier
from .pipeline import Pipeline
from .providers import Investigator, RuleSignalProvider, SignalProvider
from .runbooks import RunbookStore

log = logging.getLogger("aiops.factory")


def build_pipeline(s: Settings) -> Pipeline:
    collectors = []
    if s.kubernetes.enabled:
        try:
            collectors.append(KubernetesCollector(kubeconfig=s.kubernetes.kubeconfig, context=s.kubernetes.context,
                                                  in_cluster=s.kubernetes.in_cluster))
        except Exception as exc:  # noqa: BLE001
            log.warning("kubernetes collector disabled: %s", exc)
    if s.prometheus.enabled:
        collectors.append(PrometheusCollector(s.prometheus.url, client=build_client(s.prometheus.auth),
                                              labels=s.prometheus.labels))
    if s.loki.enabled:
        collectors.append(LokiCollector(s.loki.url, max_lines=s.context.max_log_lines,
                                       client=build_client(s.loki.auth)))
    collectors.append(GitChangesCollector(s.gitops.repo_path, s.gitops.manifests_dir))

    llms = [_local_client(c) for c in [s.llm, *s.local_llms] if c.enabled]
    return Pipeline(
        settings=s,
        collectors=collectors,
        runbooks=RunbookStore.from_dir(s.runbooks_dir),
        llms=llms,
        actor=GitOpsActor(s.gitops, s.output_dir),
        notifier=Notifier(s.notify.webhook_url),
        audit=AuditLog(s.audit_path),
        cloud_llm=build_cloud_client(s.cloud, s.llm),
        signal_providers=build_signal_providers(s),
        escalation=build_escalation(s),
    )


def _local_client(c: LLMConfig) -> LLMClient:
    return LLMClient(c.base_url, c.model, c.api_key, c.timeout_s, c.temperature, c.max_tokens, name=c.name,
                     structured_output=c.structured_output)


def build_cloud_client(cloud: CloudConfig, llm: LLMConfig):
    """The cloud second-opinion client, or None unless enabled and its API key env var is set."""
    key = os.environ.get(cloud.api_key_env)
    if not cloud.enabled or not key:
        return None
    if cloud.provider == "anthropic":
        client = ClaudeClient(cloud.model, key, cloud.timeout_s, effort=cloud.effort, name=cloud.name, kind="cloud")
    else:
        client = LLMClient(cloud.base_url, cloud.model, key, cloud.timeout_s, llm.temperature, llm.max_tokens,
                           name=cloud.name, kind="cloud", structured_output=cloud.structured_output)
    log.warning("cloud second opinion enabled: anonymised summaries may be sent to %s (%s)",
                cloud.provider, cloud.model)
    return client


def build_signal_providers(s: Settings) -> list[SignalProvider]:
    registry = {"rules": lambda: RuleSignalProvider(s.context.window_minutes)}
    return [registry[name]() for name in s.signals.providers]


def build_escalation(s: Settings) -> Investigator | None:
    """The deep investigation engine, or None. Names are validated in config.InvestigationConfig."""
    if s.investigation.escalation is None:
        return None
    raise ValueError(f"investigator {s.investigation.escalation!r} is not implemented yet")
