"""k8sgpt's analyzers as a SignalProvider (ROADMAP E2, docs/adr/0001-hybrid-engines.md).

Runs ``k8sgpt analyze --output json`` without ``--explain``: k8sgpt only lists what its analyzers find, no
model is called and nothing leaves the cluster. Known texts become our signal kinds (the rules and the
evidence score already know them); the rest is passed to the models as one ``k8sgpt_finding`` signal.

k8sgpt reads the cluster with the same read-only credentials as the Kubernetes collector.

Output shape (pkg/common/types.go in k8sgpt):
  {"status": ..., "problems": N, "results": [{"kind": "Pod", "name": "ns/pod", "parentObject": "Deployment/x",
                                               "error": [{"Text": "...", "KubernetesDoc": "", "Sensitive": []}]}]}
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from ..config import K8sGPTConfig, KubernetesConfig
from ..models import Alert, IncidentContext, Signal, Target

# Ordered: the first pattern that matches a text decides its kind. Weights stay at or below our own rules' weights
# for the same kind, so k8sgpt confirms a rule but does not outvote it.
_TEXT_RULES: list[tuple[str, re.Pattern[str], float]] = [
    ("oom_killed", re.compile(r"OOMKilled", re.I), 0.9),
    ("image_pull", re.compile(r"ErrImagePull|ImagePullBackOff|Back-off pulling image|InvalidImageName", re.I), 0.9),
    ("config_error", re.compile(
        r"CreateContainerConfigError|(configmap|secret)s? \"?[\w.-]+\"? not found|"
        r"(ConfigMap|Secret) [\w./-]+ (is used by|does not exist)", re.I), 0.8),
    ("probe_failure", re.compile(r"(Readiness|Liveness|Startup) probe failed", re.I), 0.6),
    ("disk_full", re.compile(r"DiskPressure|ephemeral[- ]storage", re.I), 0.7),
    ("node_not_ready", re.compile(r"NodeNotReady|KubeletNotReady|node is not ready|Ready=False", re.I), 0.7),
    ("crash_loop", re.compile(r"CrashLoopBackOff|back-off .{0,16}restarting failed container", re.I), 0.6),
]

Runner = Callable[[list[str], float], Awaitable[str]]


async def _run(cmd: list[str], timeout: float) -> str:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"k8sgpt exited {proc.returncode}: {err.decode('utf-8', 'replace').strip()[:300]}")
    return out.decode("utf-8", "replace")


def classify(text: str) -> tuple[str, float] | None:
    for kind, rx, weight in _TEXT_RULES:
        if rx.search(text):
            return kind, weight
    return None


def _relevant(result: dict[str, Any], target: Target) -> bool:
    """Only results about the alert's workload, pod or node; k8sgpt analyses the whole namespace."""
    kind = result.get("kind") or ""
    name = (result.get("name") or "").split("/")[-1]
    parent = (result.get("parentObject") or "").split("/")[-1]
    if kind == "Node":
        return bool(target.host) and name == target.host
    keys = [k for k in (target.workload, target.pod, target.service) if k]
    if not keys:
        return not target.host  # namespace-wide only when the alert names no workload, pod or host
    return any(name == k or name.startswith(f"{k}-") or parent == k for k in keys)


def to_signals(output: dict[str, Any], target: Target, max_unmapped: int = 5) -> list[Signal]:
    best: dict[str, Signal] = {}
    unmapped: list[str] = []
    for res in output.get("results") or []:
        if not _relevant(res, target):
            continue
        obj = f"{res.get('kind')}/{res.get('name')}"
        for failure in res.get("error") or []:
            text = (failure.get("Text") or "").strip()
            if not text:
                continue
            hit = classify(text)
            if hit is None:
                unmapped.append(f"{obj}: {text}")
                continue
            kind, weight = hit
            if kind not in best or weight > best[kind].weight:
                best[kind] = Signal(kind=kind, detail=f"k8sgpt {obj}: {text}", weight=weight, source="k8sgpt",
                                    data={"object": obj})
    if unmapped:
        # One signal (merge_signals keeps one per kind); the model reads the texts.
        best["k8sgpt_finding"] = Signal(kind="k8sgpt_finding", detail="; ".join(unmapped[:max_unmapped]),
                                        weight=0.3, source="k8sgpt", data={"count": len(unmapped)})
    return sorted(best.values(), key=lambda s: -s.weight)


class K8sGPTSignalProvider:
    name = "k8sgpt"

    def __init__(self, cfg: K8sGPTConfig, kube: KubernetesConfig | None = None, runner: Runner | None = None):
        self.cfg = cfg
        self.kube = kube or KubernetesConfig()
        self.runner = runner or _run

    def command(self, namespace: str | None) -> list[str]:
        cmd = [self.cfg.binary, "analyze", "--output", "json"]
        if self.cfg.filters:
            cmd += ["--filter", ",".join(self.cfg.filters)]
        if namespace:
            cmd += ["--namespace", namespace]
        if not self.kube.in_cluster:
            if self.kube.kubeconfig:
                cmd += ["--kubeconfig", self.kube.kubeconfig]
            if self.kube.context:
                cmd += ["--kubecontext", self.kube.context]
        return cmd  # never --explain: no model, nothing leaves the cluster

    async def signals(self, alert: Alert, target: Target, ctx: IncidentContext, reference: datetime) -> list[Signal]:
        if not target.namespace and not target.host:
            return []
        raw = await self.runner(self.command(target.namespace), self.cfg.timeout_s)
        return to_signals(json.loads(raw or "{}"), target, self.cfg.max_unmapped)
