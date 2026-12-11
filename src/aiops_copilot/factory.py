"""Wire a Pipeline from Settings."""

from __future__ import annotations

import logging
import os

from .actions import ActionRunner, GitOpsActor
from .audit import AuditLog
from .collectors import (
    DatabaseCollector,
    ExternalCollector,
    GitChangesCollector,
    KubernetesCollector,
    LogSearchCollector,
    LokiCollector,
    NetworkCollector,
    NutanixCollector,
    PrometheusCollector,
    RemoteGitCollector,
    TracingCollector,
    VMwareCollector,
)
from .collectors.changes import is_git_checkout
from .config import CloudConfig, LLMConfig, Settings
from .httpclient import build_client
from .knowledge import KnowledgeBase
from .llm import ClaudeClient, LLMClient
from .notify import NotificationHub
from .pipeline import Pipeline
from .providers import Investigator, RuleSignalProvider, SignalProvider
from .runbooks import RunbookStore

log = logging.getLogger("aiops.factory")


def build_pipeline(s: Settings, store=None) -> Pipeline:
    """store: the Store the server uses; the knowledge base keeps its sqlite vectors there."""
    collectors = []
    if s.kubernetes.enabled:
        try:
            collectors.append(KubernetesCollector(kubeconfig=s.kubernetes.kubeconfig, context=s.kubernetes.context,
                                                  in_cluster=s.kubernetes.in_cluster))
        except Exception as exc:  # noqa: BLE001
            log.warning("kubernetes collector disabled: %s", exc)
    prometheus = None
    if s.prometheus.enabled:
        prometheus = PrometheusCollector(s.prometheus.url, client=build_client(s.prometheus.auth),
                                         labels=s.prometheus.labels)
        collectors.append(prometheus)
        if s.network.enabled:
            collectors.append(NetworkCollector(s.network, prometheus))
    if s.loki.enabled:
        collectors.append(LokiCollector(s.loki.url, max_lines=s.context.max_log_lines,
                                       client=build_client(s.loki.auth)))
    if s.log_search.enabled:
        collectors.append(LogSearchCollector(s.log_search, client=build_client(s.log_search.auth, timeout=20)))
    if s.tracing.enabled:
        collectors.append(TracingCollector(s.tracing, client=build_client(s.tracing.auth, timeout=20)))
    if s.vmware.enabled:
        collectors.append(VMwareCollector(s.vmware))
    if s.nutanix.enabled:
        collectors.append(NutanixCollector(s.nutanix))
    if s.database.enabled and s.database.targets:
        collectors.append(DatabaseCollector(s.database))
    if is_git_checkout(s.gitops.repo_path):
        collectors.append(GitChangesCollector(s.gitops.repo_path, s.gitops.manifests_dir))
    else:
        log.info("git collector off: %s is not a git checkout", s.gitops.repo_path)
    if s.git.repos:
        collectors.append(RemoteGitCollector(s.git.repos))
    collectors.extend(ExternalCollector(c, s.kubernetes) for c in s.collectors if c.enabled)

    llms = [_local_client(c) for c in [s.llm, *s.local_llms] if c.enabled]
    return Pipeline(
        settings=s,
        collectors=collectors,
        runbooks=RunbookStore.from_dir(s.runbooks_dir, *s.extra_runbooks_dirs),
        llms=llms,
        actor=GitOpsActor(s.gitops, s.output_dir),
        runner=ActionRunner.from_settings(s) if s.actions else None,
        notifier=NotificationHub.from_settings(s),
        audit=AuditLog(s.audit_path),
        cloud_llm=build_cloud_client(s.cloud, s.llm),
        signal_providers=build_signal_providers(s),
        escalation=build_escalation(s),
        knowledge=build_knowledge(s, store),
    )


def build_knowledge(s: Settings, store=None) -> KnowledgeBase | None:
    if not s.knowledge.enabled:
        return None
    if store is None and s.knowledge.backend == "sqlite":
        from .store import Store  # noqa: PLC0415

        store = Store(s.store_path)
    try:
        return KnowledgeBase.build(s.knowledge, store)
    except Exception as exc:  # noqa: BLE001 - run without memory rather than not at all
        log.warning("knowledge base disabled: %s", exc)
        return None


def _local_client(c: LLMConfig) -> LLMClient:
    return LLMClient(c.base_url, c.model, c.api_key, c.timeout_s, c.temperature, c.max_tokens, name=c.name,
                     structured_output=c.structured_output)


def build_cloud_client(cloud: CloudConfig, llm: LLMConfig):
    """The cloud second-opinion client, or None unless enabled and its API key env var is set.

    api_key_env null means the endpoint holds the key itself (the LLM gateway, ADR 0008).
    """
    key = os.environ.get(cloud.api_key_env) if cloud.api_key_env else "none"
    if not cloud.enabled or not key:
        return None
    if cloud.provider == "anthropic":
        client = ClaudeClient(cloud.model, key if cloud.api_key_env else None, cloud.timeout_s, effort=cloud.effort,
                              name=cloud.name, kind="cloud")
    else:
        client = LLMClient(cloud.base_url, cloud.model, key, cloud.timeout_s, llm.temperature, llm.max_tokens,
                           name=cloud.name, kind="cloud", structured_output=cloud.structured_output)
    log.warning("cloud second opinion enabled: anonymised summaries may be sent to %s (%s)",
                cloud.provider, cloud.model)
    return client


def build_signal_providers(s: Settings) -> list[SignalProvider]:
    def k8sgpt() -> SignalProvider:
        from .providers.k8sgpt import K8sGPTSignalProvider  # noqa: PLC0415

        return K8sGPTSignalProvider(s.signals.k8sgpt, s.kubernetes)

    registry = {"rules": lambda: RuleSignalProvider(s.context.window_minutes), "k8sgpt": k8sgpt}
    return [registry[name]() for name in s.signals.providers]


def build_escalation(s: Settings) -> list[Investigator]:
    """Deep investigation engines in the order they are tried. Names are validated in InvestigationConfig."""
    if s.investigation.escalation is None:
        return []
    if s.investigation.escalation == "holmesgpt":
        from .providers.holmes import HolmesGPTInvestigator  # noqa: PLC0415

        h = s.investigation.holmesgpt
        engines: list[Investigator] = [HolmesGPTInvestigator(h, model=h.model, kind="local")]
        if h.cloud_model:
            engines.append(HolmesGPTInvestigator(h, model=h.cloud_model, kind="cloud"))
        return engines
    raise ValueError(f"investigator {s.investigation.escalation!r} is not implemented")
