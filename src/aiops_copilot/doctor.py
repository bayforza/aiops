"""Preflight for an environment: can every source be reached, and is the cluster access really read-only?

    aiops-copilot -c environments/ops.yaml doctor

Exit code 1 when a check fails. On a live environment, cluster credentials that can write are a failure.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import HttpAuth, Settings
from .httpclient import build_client

# Verbs the copilot never needs. If the credentials allow any of these, they are not read-only.
WRITE_PROBES: list[tuple[str, str, str, str]] = [
    # (verb, group, resource, subresource)
    ("create", "", "pods", ""),
    ("delete", "", "pods", ""),
    ("create", "", "pods", "exec"),
    ("patch", "apps", "deployments", ""),
    ("update", "apps", "deployments", ""),
    ("get", "", "secrets", ""),
]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True

    def line(self) -> str:
        mark = "OK  " if self.ok else ("FAIL" if self.required else "WARN")
        return f"[{mark}] {self.name:<22} {self.detail}"


async def _http(name: str, url: str, auth: HttpAuth, path: str, describe) -> Check:
    try:
        async with build_client(auth, timeout=10) as client:
            resp = await client.get(url.rstrip("/") + path)
            resp.raise_for_status()
            return Check(name, True, f"{url} - {describe(resp)}")
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        return Check(name, False, f"{url} - {exc}")


def _prom_detail(resp: httpx.Response) -> str:
    result = resp.json().get("data", {}).get("result", [])
    n = int(float(result[0]["value"][1])) if result else 0
    return f"{n} kube-state-metrics series" if n else "reachable, but no kube-state-metrics series (RCA will be thin)"


def _am_detail(resp: httpx.Response) -> str:
    return f"Alertmanager {resp.json().get('versionInfo', {}).get('version', '?')}"


def check_kubernetes(s: Settings, auth_api: Any = None, core_api: Any = None) -> list[Check]:
    k = s.kubernetes
    live = s.environment.kind == "live"
    if not k.enabled:
        return [Check("kubernetes", True, "disabled", required=False)]
    where = "in-cluster ServiceAccount" if k.in_cluster else f"context {k.context or '(current)'}"
    try:
        if auth_api is None or core_api is None:
            from kubernetes import client

            from .collectors.kubernetes import load_kube

            load_kube(k.kubeconfig, k.context, k.in_cluster)
            auth_api, core_api = client.AuthorizationV1Api(), client.CoreV1Api()
        core_api.list_namespace(limit=1)
        checks = [Check("kubernetes", True, f"{where} reachable")]
    except Exception as exc:  # noqa: BLE001
        return [Check("kubernetes", False, f"{where}: {exc}")]

    from kubernetes import client as kc

    allowed = []
    for verb, group, resource, sub in WRITE_PROBES:
        review = kc.V1SelfSubjectAccessReview(spec=kc.V1SelfSubjectAccessReviewSpec(
            resource_attributes=kc.V1ResourceAttributes(verb=verb, group=group, resource=resource,
                                                        subresource=sub or None)))
        if auth_api.create_self_subject_access_review(review).status.allowed:
            allowed.append(f"{verb} {resource}{'/' + sub if sub else ''}")
    if allowed:
        checks.append(Check("read-only access", False, "credentials can " + ", ".join(allowed)
                            + (" - use the aiops-copilot-ro kubeconfig" if live else " (fine on a lab cluster)"),
                            required=live))
    else:
        checks.append(Check("read-only access", True, "no write verbs and no secrets"))
    return checks


def _input_check(inp: Any) -> Check:
    """Configuration of one alert input: its secrets are set (the request itself comes from the tool)."""
    name = f"input {inp.name}"[:22]
    if inp.kind == "email" or inp.mode == "poll":
        missing = [e for e in (inp.auth.token_env, inp.auth.password_env,
                               inp.imap.password_env if inp.imap else None) if e and not os.environ.get(e)]
        where = inp.url or (inp.imap.host if inp.imap else "?")
        detail = f"{inp.kind}, polls {where} every {inp.interval_s:g} s"
    else:
        missing = [e for e in (inp.token_env, inp.signing_secret_env) if e and not os.environ.get(e)]
        detail = f"{inp.kind}, POST /webhook/{inp.name}" + ("" if inp.token_env else " (shared webhook token)")
    if missing:
        return Check(name, False, f"{detail}; not set: {', '.join(missing)}")
    return Check(name, True, detail)


def _notification_check(cfg: Any) -> Check:
    """One notification channel: its secrets are set. Nothing is sent (use Test in the UI for that)."""
    import httpx  # noqa: PLC0415

    from .notify.channels import CHANNELS  # noqa: PLC0415

    ch = CHANNELS[cfg.kind](cfg, httpx.AsyncClient())
    name = f"notify {cfg.name}"[:22]
    missing = [e for e in ch.secrets() if e.startswith("(") or not os.environ.get(e)]
    if cfg.kind in ("slack", "teams", "grafana_irm", "webhook") and not (cfg.url or cfg.url_env or cfg.token_env):
        missing.append("url or url_env")
    detail = f"{cfg.kind}, events: {', '.join(ch.events)}"
    if missing:
        return Check(name, False, f"{detail}; not set: {', '.join(missing)}", required=False)
    return Check(name, True, detail, required=False)


def _action_check(cfg: Any, level: int) -> Check:
    """One action: its secrets are set. Nothing runs."""
    name = f"action {cfg.name}"[:22]
    envs = [cfg.token_env, cfg.auth.token_env, cfg.auth.password_env]
    missing = [e for e in envs if e and not os.environ.get(e)]
    needs_url = cfg.kind in ("argocd_sync", "ansible_job", "jenkins_job", "azure_devops_pipeline", "webhook")
    if needs_url and not cfg.url:
        missing.append("url")
    detail = f"{cfg.kind}" + ("" if level >= 2 else f"; idle at autonomy_level {level} (needs 2+)")
    if missing:
        return Check(name, False, f"{detail}; not set: {', '.join(missing)}", required=False)
    return Check(name, True, detail, required=False)


def _collector_check(cfg: Any) -> Check:
    """One external collector: its secrets are set (the source is asked during an analysis)."""
    name = f"source {cfg.name}"[:22]
    envs = [cfg.token_env, cfg.app_key_env, cfg.auth.token_env, cfg.auth.password_env]
    missing = [e for e in envs if e and not os.environ.get(e)]
    if cfg.kind in ("argocd", "splunk", "dynatrace", "jenkins", "azure_devops") and not cfg.url:
        missing.append("url")
    if missing:
        return Check(name, False, f"{cfg.kind}; not set: {', '.join(missing)}", required=False)
    return Check(name, True, cfg.kind, required=False)


async def run_checks(s: Settings) -> list[Check]:
    env = s.environment
    checks = [Check("environment", True, f"{env.name} ({env.kind})")]
    tasks = []
    if s.prometheus.enabled:
        from urllib.parse import quote

        from .collectors.prometheus import with_labels

        q = with_labels("count(kube_pod_container_status_restarts_total{})", s.prometheus.labels)
        tasks.append(_http("prometheus", s.prometheus.url, s.prometheus.auth,
                           "/api/v1/query?query=" + quote(q), _prom_detail))
    if s.loki.enabled:
        tasks.append(_http("loki", s.loki.url, s.loki.auth, "/ready", lambda r: "ready"))
    for inp in s.effective_inputs():
        checks.append(_input_check(inp))
        if inp.mode == "poll" and inp.kind == "alertmanager" and inp.url:
            tasks.append(_http("alertmanager", inp.url, inp.auth, "/api/v2/status", _am_detail))
    checks.extend(_collector_check(c) for c in s.collectors if c.enabled)
    checks.extend(_notification_check(n) for n in s.effective_notifications())
    checks.extend(_action_check(a, s.policy.autonomy_level) for a in s.actions if a.enabled)
    for c in [s.llm, *s.local_llms]:
        if c.enabled:
            tasks.append(_http(f"llm {c.name or c.model}"[:22], c.base_url, HttpAuth(), "/models",
                               lambda r: "reachable"))
    results = await asyncio.gather(*tasks)
    for r in results:
        if r.name.startswith("llm"):
            r.required = False  # rules-only analysis still works
    checks.extend(results)
    checks.extend(await asyncio.to_thread(check_kubernetes, s))

    repo = Path(s.gitops.repo_path) / s.gitops.manifests_dir
    checks.append(Check("gitops", repo.exists(), f"{repo} {'found' if repo.exists() else 'missing'}; "
                        f"dry_run={s.gitops.dry_run}", required=False))
    checks.append(Check("cloud", True, "enabled" if s.cloud.enabled else "off - nothing leaves this host",
                        required=False))
    return checks


def main(s: Settings) -> int:
    checks = asyncio.run(run_checks(s))
    for c in checks:
        print(c.line())
    failed = [c for c in checks if c.required and not c.ok]
    print(f"\n{len(failed)} required check(s) failed" if failed else "\nready")
    return 1 if failed else 0
