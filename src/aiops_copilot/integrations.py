"""Read-only views of the configured collectors and actions for the UI.

The configuration itself comes from the Helm values (config.collectors, config.actions, ...); these views only
show it, together with what recent incidents say about each entry. Secrets are never returned: only the name
of the environment variable and whether it is set.
"""

from __future__ import annotations

import os
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from .config import HttpAuth, Settings
from .models import Incident

# Built-in collectors: what they read and where their settings live in the values file.
BUILTIN = {
    "kubernetes": ("changes, state", "kubernetes"),
    "prometheus": ("metrics", "prometheus"),
    "network": ("metrics", "network"),
    "loki": ("logs", "loki"),
    "elasticsearch": ("logs", "log_search"),
    "opensearch": ("logs", "log_search"),
    "graylog": ("logs", "log_search"),
    "tempo": ("traces", "tracing"),
    "jaeger": ("traces", "tracing"),
    "vmware": ("infrastructure", "vmware"),
    "nutanix": ("infrastructure", "nutanix"),
    "database": ("database", "database"),
    "git": ("changes", "gitops"),
    "git-remote": ("changes", "git"),
}
# External collector kinds (config.collectors): what they read.
EXTERNAL_DATA = {
    "argocd": "changes, state", "flux": "changes, state", "splunk": "logs", "datadog": "logs, metrics",
    "dynatrace": "logs, problems", "github_actions": "changes", "gitlab_ci": "changes", "jenkins": "changes",
    "azure_devops": "changes",
}


def _host(url: str | None) -> str | None:
    """Scheme and host only: paths and query strings can carry tokens."""
    if not url:
        return None
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}" if p.netloc else url


def _secret(name: str | None) -> dict[str, Any] | None:
    return {"env": name, "set": bool(os.environ.get(name))} if name else None


def _credentials(token_env: str | None, auth: HttpAuth | None, *extra: str | None) -> list[dict[str, Any]]:
    names = [token_env, *extra]
    if auth is not None:
        names += [auth.token_env, auth.password_env]
    return [s for s in (_secret(n) for n in dict.fromkeys(names)) if s]


def _errors(name: str, incidents: list[Incident]) -> tuple[int, str | None, str | None]:
    """How many recent incidents had an error from this collector, and the newest one."""
    count, last, at = 0, None, None
    for inc in incidents:  # newest first
        hit = [e for e in inc.context.errors if e.startswith((f"{name}:", f"{name}/"))]
        if hit:
            count += 1
            if last is None:
                last, at = hit[0], inc.created_at.isoformat()
    return count, last, at


def _builtin_url(s: Settings, section: str) -> str | None:
    cfg = getattr(s, section, None)
    if section == "kubernetes":
        return "in-cluster ServiceAccount" if s.kubernetes.in_cluster else (s.kubernetes.context or "kubeconfig")
    if section == "gitops":
        return s.gitops.repo_path
    if section == "git":
        return ", ".join(r.repo for r in s.git.repos)
    if section == "database":
        return ", ".join(t.name for t in s.database.targets)
    return _host(getattr(cfg, "url", None))


def collectors_view(s: Settings, collectors: list[Any], incidents: list[Incident]) -> list[dict[str, Any]]:
    by_name = {c.name: c for c in s.collectors if c.enabled}
    out = []
    for col in collectors:
        name = col.name
        cfg = by_name.get(name)
        n_err, last_error, last_error_at = _errors(name, incidents)
        if cfg is not None:
            row = {
                "name": name, "kind": cfg.kind, "builtin": False, "data": EXTERNAL_DATA.get(cfg.kind, ""),
                "url": _host(cfg.url), "values": f"config.collectors[{name}]",
                "params": cfg.params, "lookback_minutes": cfg.lookback_minutes, "timeout_s": cfg.timeout_s,
                "namespaces": cfg.namespaces, "workloads": cfg.workloads,
                "credentials": _credentials(cfg.token_env, cfg.auth, cfg.app_key_env),
            }
        else:
            data, section = BUILTIN.get(name, ("", name))
            auth = getattr(getattr(s, section, None), "auth", None)
            row = {
                "name": name, "kind": name, "builtin": True, "data": data, "url": _builtin_url(s, section),
                "values": f"config.{section}", "params": {}, "namespaces": [], "workloads": [],
                "credentials": _credentials(None, auth if isinstance(auth, HttpAuth) else None),
            }
        # Healthy now = the newest incident had no error from it; older errors stay visible as history.
        newest_failed = bool(incidents) and bool(_errors(name, incidents[:1])[0])
        row.update({"incidents": len(incidents), "errors": n_err, "last_error": last_error,
                    "last_error_at": last_error_at, "failing": newest_failed})
        out.append(row)
    return out


def actions_view(s: Settings, runbooks: Any, incidents: list[Incident]) -> dict[str, Any]:
    used_by: dict[str, list[str]] = {}
    for rb in getattr(runbooks, "runbooks", {}).values():
        for step in rb.remediation.actions:
            used_by.setdefault(step.action, []).append(rb.id)
    runs: dict[str, Counter] = {}
    last: dict[str, dict[str, Any]] = {}
    for inc in incidents:  # newest first
        for st in inc.action_plan:
            runs.setdefault(st.action, Counter())[st.status] += 1
            last.setdefault(st.action, {"incident": inc.id, "status": st.status,
                                        "at": (st.finished_at or inc.created_at).isoformat()})
    actions = [{
        "name": a.name, "kind": a.kind, "enabled": a.enabled, "url": _host(a.url), "params": a.params,
        "timeout_s": a.timeout_s, "values": f"config.actions[{a.name}]",
        "credentials": _credentials(a.token_env, a.auth),
        "runbooks": sorted(set(used_by.get(a.name, []))),
        "auto_approved": [x for x in s.policy.auto_approve if x.endswith((f":{a.name}", ":*"))],
        "runs": dict(runs.get(a.name, {})), "last": last.get(a.name),
    } for a in s.actions]
    p = s.policy
    return {
        "policy": {"autonomy_level": p.autonomy_level, "min_confidence": p.min_confidence,
                   "auto_approve": p.auto_approve, "approver_role": p.approver_role,
                   "verify_after_actions": p.verify_after_actions, "dry_run": s.gitops.dry_run,
                   "environment": s.environment.kind,
                   "allow_actions": s.environment.allow_actions,
                   "allow_auto_actions": s.environment.allow_auto_actions},
        "actions": actions,
        "waiting": sum(1 for inc in incidents for st in inc.action_plan if st.status == "awaiting_approval"),
    }


def inputs_view(s: Settings, summary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The inputs' counters (InputHub.summary) with the settings that matter when one goes quiet."""
    cfgs = {c.name: c for c in s.effective_inputs()}
    out = []
    for row in summary:
        c = cfgs.get(row["name"])
        if c is None:
            out.append(row)
            continue
        polled = row.get("mode") == "poll"
        out.append({
            **row, "values": f"config.inputs[{c.name}]",
            "url": _host(c.imap.host if c.imap else c.url) if polled else None,
            "interval_s": c.interval_s if polled else None,
            "filters": {k: v for k, v in {"namespaces": c.namespaces, "exclude_namespaces": c.exclude_namespaces,
                                          "severities": c.severities}.items() if v},
            "credentials": _credentials(c.token_env, c.auth, c.signing_secret_env,
                                        c.imap.password_env if c.imap else None),
        })
    return out


# Channels whose URL is not itself a secret (a Slack or Teams webhook URL is).
_SHOW_HOST = {"webhook", "grafana_irm", "opsgenie", "jira", "servicenow"}


def channels_view(s: Settings, summary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The channels' counters (NotificationHub.summary) with their filters."""
    cfgs = {c.name: c for c in s.effective_notifications()}
    out = []
    for row in summary:
        c = cfgs.get(row["name"])
        if c is None:
            out.append(row)
            continue
        out.append({
            **row, "values": f"config.notifications[{c.name}]",
            "url": c.smtp.host if c.kind == "email" else (_host(c.url) if c.kind in _SHOW_HOST else None),
            "channel": c.channel,
            "filters": {k: v for k, v in {"severities": c.severities, "namespaces": c.namespaces,
                                          "sources": c.sources, "categories": c.categories}.items() if v}
            | ({"min_confidence": c.min_confidence} if c.min_confidence else {}),
            "interactive": c.interactive,
            "credentials": _credentials(c.token_env, c.auth, c.url_env, c.signing_secret_env,
                                        c.smtp.password_env if c.kind == "email" else None),
        })
    return out
