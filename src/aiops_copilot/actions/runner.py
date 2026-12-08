"""Run approved actions through the organisation's delivery systems (docs/actions.md, ADR 0007).

The copilot never runs kubectl apply or exec. Every action asks another system to do the change: Argo CD
or Flux to sync, AWX / Ansible Automation Platform to run a job template, a CI system to run a pipeline,
or any HTTP endpoint. That system keeps its own history; the copilot keeps the plan and who approved it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from ..config import ActionConfig, Settings
from ..httpclient import build_client
from ..models import ActionStep, Incident, utcnow
from ..notify.message import fill
from ..runbooks import Runbook

log = logging.getLogger("aiops.actions")


class ActionError(Exception):
    pass


def _env(name: str | None, what: str) -> str:
    if not name:
        raise ActionError(f"{what} is not configured (token_env)")
    value = os.environ.get(name)
    if not value:
        raise ActionError(f"{what}: environment variable {name} is not set")
    return value


def _check(resp: httpx.Response) -> httpx.Response:
    if resp.status_code >= 400:
        raise ActionError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    return resp


def context(incident: Incident) -> dict[str, Any]:
    """What {{ placeholders }} in action params can read."""
    inc = incident.model_dump(mode="json")
    return {"incident": inc, "target": inc["target"], "alert": inc["alert"], "labels": inc["alert"]["labels"],
            "analysis": inc["analysis"], "id": incident.id}


def _need(params: dict[str, Any], *keys: str) -> list[Any]:
    missing = [k for k in keys if params.get(k) in (None, "")]
    if missing:
        raise ActionError(f"missing params: {', '.join(missing)}")
    return [params[k] for k in keys]


class ActionRunner:
    def __init__(self, actions: list[ActionConfig], settings: Settings | None = None,
                 client: httpx.AsyncClient | None = None):
        self.actions = {a.name: a for a in actions if a.enabled}
        self.settings = settings
        self.client = client
        self._clients: dict[str, httpx.AsyncClient] = {}

    @classmethod
    def from_settings(cls, s: Settings, client: httpx.AsyncClient | None = None) -> ActionRunner:
        return cls(s.actions, settings=s, client=client)

    # --- planning ----------------------------------------------------------------------------------

    def plan(self, incident: Incident, runbook: Runbook | None, auto_approve: list[str],
             auto: bool) -> list[ActionStep]:
        """The runbook's steps with params filled from the incident; steps naming an unknown action are left out."""
        if runbook is None:
            return []
        ctx = context(incident)
        steps = []
        for n, rs in enumerate(runbook.remediation.actions, 1):
            cfg = self.actions.get(rs.action)
            if cfg is None:
                # The runbook names an action this installation does not configure: not part of the plan.
                log.info("runbook %s: no enabled action named %r, step left out", runbook.id, rs.action)
                continue
            params = fill({**cfg.params, **rs.params}, ctx)
            allowed = auto and (f"{runbook.id}:{rs.action}" in auto_approve or f"{runbook.id}:*" in auto_approve)
            steps.append(ActionStep(id=f"s{n}", runbook_id=runbook.id, action=rs.action, kind=cfg.kind,
                                    params=params, auto=allowed,
                                    status="approved" if allowed else "awaiting_approval",
                                    decided_by="policy" if allowed else None,
                                    decided_at=utcnow() if allowed else None))
        return steps

    # --- running -----------------------------------------------------------------------------------

    async def run_plan(self, incident: Incident, only_approved: bool = True) -> list[ActionStep]:
        """Run approved steps in order. The first failure stops the rest (they stay as they are)."""
        ran = []
        for step in incident.action_plan:
            if step.status in ("succeeded", "skipped", "rejected"):
                continue
            if step.status != "approved" and only_approved:
                break  # a later step waits for approval of this one
            await self.run_step(step)
            ran.append(step)
            if step.status != "succeeded":
                break
        return ran

    async def run_step(self, step: ActionStep) -> ActionStep:
        cfg = self.actions.get(step.action)
        step.started_at = utcnow()
        step.status = "running"
        try:
            if cfg is None:
                raise ActionError(f"no enabled action named {step.action!r}")
            detail, url = await getattr(self, f"_{cfg.kind}")(cfg, step.params)
            step.status, step.detail, step.url = "succeeded", detail, url
        except (ActionError, httpx.HTTPError) as exc:
            step.status, step.detail = "failed", (str(exc) or type(exc).__name__)[:500]
            log.warning("action %s (%s) failed: %s", step.action, step.kind, step.detail)
        except Exception as exc:  # noqa: BLE001 - a broken adapter fails the step, not the server
            step.status, step.detail = "failed", f"{type(exc).__name__}: {exc}"[:500]
            log.exception("action %s crashed", step.action)
        step.finished_at = utcnow()
        return step

    def _client(self, cfg: ActionConfig) -> httpx.AsyncClient:
        a = cfg.auth
        if self.client is not None and not (a.username or a.headers or a.ca_file):
            return self.client
        if cfg.name not in self._clients:
            try:
                self._clients[cfg.name] = build_client(a, timeout=cfg.timeout_s)
            except RuntimeError as exc:
                raise ActionError(str(exc)) from exc
        return self._clients[cfg.name]

    def _bearer(self, cfg: ActionConfig, what: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {_env(cfg.token_env, what)}"}

    # --- adapters: each returns (detail, url of the run) ---------------------------------------------

    async def _argocd_sync(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        (app,) = _need(p, "application")
        url = (cfg.url or "").rstrip("/")
        if not url:
            raise ActionError("argocd_sync needs url (the Argo CD server)")
        body: dict[str, Any] = {"prune": bool(p.get("prune", False)), "dryRun": bool(p.get("dry_run", False))}
        if p.get("revision"):
            body["revision"] = str(p["revision"])
        query = {"appNamespace": p["app_namespace"]} if p.get("app_namespace") else None
        _check(await self._client(cfg).post(f"{url}/api/v1/applications/{quote(str(app), safe='')}/sync",
                                            json=body, params=query, headers=self._bearer(cfg, "argo cd token")))
        link = str(p.get("ui_url") or url).rstrip("/")  # the Argo CD UI as people reach it, for the link
        return f"sync of application {app} requested", f"{link}/applications/{app}"

    async def _flux_reconcile(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        name, namespace = _need(p, "name", "namespace")
        kind = str(p.get("kind", "Kustomization"))
        group, version, plural = {
            "Kustomization": ("kustomize.toolkit.fluxcd.io", "v1", "kustomizations"),
            "HelmRelease": ("helm.toolkit.fluxcd.io", "v2", "helmreleases"),
            "GitRepository": ("source.toolkit.fluxcd.io", "v1", "gitrepositories"),
            "OCIRepository": ("source.toolkit.fluxcd.io", "v1beta2", "ocirepositories"),
            "HelmRepository": ("source.toolkit.fluxcd.io", "v1", "helmrepositories"),
        }.get(kind, (None, None, None))
        if group is None:
            raise ActionError(f"flux kind {kind!r}: Kustomization, HelmRelease, GitRepository, OCIRepository, "
                              "HelmRepository")
        group = str(p.get("group", group))
        version = str(p.get("version", version))
        stamp = datetime.now().astimezone().isoformat()
        body = {"metadata": {"annotations": {"reconcile.fluxcd.io/requestedAt": stamp}}}

        def patch() -> None:
            from kubernetes import client, config  # noqa: PLC0415

            k = self.settings.kubernetes if self.settings else None
            if cfg.kubeconfig:
                api_client = config.new_client_from_config(cfg.kubeconfig, context=cfg.context)
            elif k is not None and k.in_cluster:
                config.load_incluster_config()
                api_client = client.ApiClient()
            else:
                api_client = config.new_client_from_config(k.kubeconfig if k else None,
                                                           context=k.context if k else None)
            client.CustomObjectsApi(api_client).patch_namespaced_custom_object(
                group, version, namespace, plural, name, body)

        try:
            await asyncio.to_thread(patch)
        except Exception as exc:  # noqa: BLE001 - ApiException, config errors
            raise ActionError(f"flux reconcile of {kind} {namespace}/{name}: {str(exc)[:300]}") from exc
        return f"reconcile of {kind} {namespace}/{name} requested", None

    async def _ansible_job(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        (template,) = _need(p, "job_template")
        url = (cfg.url or "").rstrip("/")
        prefix = str(p.get("api_prefix", "/api/v2")).rstrip("/")  # AAP 2.5+: /api/controller/v2
        body: dict[str, Any] = {}
        for key in ("extra_vars", "limit", "inventory", "job_tags", "skip_tags"):
            if p.get(key) not in (None, "", {}):
                body[key] = p[key]
        resp = _check(await self._client(cfg).post(f"{url}{prefix}/job_templates/{template}/launch/", json=body,
                                                   headers=self._bearer(cfg, "AWX token")))
        job = resp.json().get("job") or resp.json().get("id")
        return f"job template {template} launched (job {job})", f"{url}/#/jobs/playbook/{job}" if job else None

    async def _github_workflow(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        repo, workflow = _need(p, "repo", "workflow")
        ref = str(p.get("ref", "main"))
        api = (cfg.url or "https://api.github.com").rstrip("/")
        body = {"ref": ref, "inputs": {k: str(v) for k, v in (p.get("inputs") or {}).items()}}
        _check(await self._client(cfg).post(f"{api}/repos/{repo}/actions/workflows/{workflow}/dispatches",
                                            json=body, headers={**self._bearer(cfg, "github token"),
                                                                "Accept": "application/vnd.github+json"}))
        web = "https://github.com" if api == "https://api.github.com" else api.removesuffix("/api/v3")
        return f"workflow {workflow} dispatched on {ref}", f"{web}/{repo}/actions/workflows/{workflow}"

    async def _gitlab_pipeline(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        (project,) = _need(p, "project")
        ref = str(p.get("ref", "main"))
        url = (cfg.url or "https://gitlab.com").rstrip("/")
        form = {"token": _env(cfg.token_env, "gitlab trigger token"), "ref": ref}
        form.update({f"variables[{k}]": str(v) for k, v in (p.get("variables") or {}).items()})
        resp = _check(await self._client(cfg).post(
            f"{url}/api/v4/projects/{quote(str(project), safe='')}/trigger/pipeline", data=form))
        data = resp.json()
        return f"pipeline {data.get('id')} started on {ref}", data.get("web_url")

    async def _jenkins_job(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        (job,) = _need(p, "job")
        url = (cfg.url or "").rstrip("/")
        path = "/job/" + "/job/".join(quote(part, safe="") for part in str(job).strip("/").split("/"))
        params = {k: str(v) for k, v in (p.get("parameters") or {}).items()}
        endpoint = f"{url}{path}/buildWithParameters" if params else f"{url}{path}/build"
        # Basic auth with a user's API token (auth.username + auth.password_env) needs no CSRF crumb.
        resp = _check(await self._client(cfg).post(endpoint, data=params or None))
        return f"job {job} queued", resp.headers.get("location") or f"{url}{path}"

    async def _azure_devops_pipeline(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        project, pipeline = _need(p, "project", "pipeline_id")
        org = (cfg.url or "").rstrip("/")  # https://dev.azure.com/<organization>
        pat = _env(cfg.token_env, "azure devops PAT")
        auth = "Basic " + base64.b64encode(f":{pat}".encode()).decode()
        body: dict[str, Any] = {}
        if p.get("branch"):
            ref = str(p["branch"])
            body["resources"] = {"repositories": {"self": {"refName": ref if ref.startswith("refs/")
                                                              else f"refs/heads/{ref}"}}}
        if p.get("template_parameters"):
            body["templateParameters"] = p["template_parameters"]
        if p.get("variables"):
            body["variables"] = {k: {"value": str(v)} for k, v in p["variables"].items()}
        resp = _check(await self._client(cfg).post(
            f"{org}/{quote(str(project), safe='')}/_apis/pipelines/{pipeline}/runs", params={"api-version": "7.1"},
            json=body, headers={"Authorization": auth}))
        data = resp.json()
        web = ((data.get("_links") or {}).get("web") or {}).get("href")
        return f"pipeline {pipeline} run {data.get('id')} queued", web

    async def _webhook(self, cfg: ActionConfig, p: dict[str, Any]) -> tuple[str, str | None]:
        url = cfg.url
        if not url:
            raise ActionError("webhook action needs url")
        headers = self._bearer(cfg, "webhook token") if cfg.token_env else {}
        method = str(p.get("method", "POST")).upper()
        body = p.get("body", {k: v for k, v in p.items() if k != "method"})
        resp = _check(await self._client(cfg).request(method, url, json=body, headers=headers))
        return f"{method} {url}: HTTP {resp.status_code}", None
