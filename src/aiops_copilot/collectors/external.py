"""More read-only sources from one `collectors:` list (docs/collectors.md).

Changes: Argo CD and Flux sync history, CI/CD runs (GitHub Actions, GitLab CI, Jenkins, Azure DevOps).
Logs: Splunk, Datadog, Dynatrace. Metrics: Datadog queries. Problems: Dynatrace. Every call is a read
(GET, or a search POST); give each source a read-only token.

What a source finds lands where the rest of the pipeline already looks: deploys and runs in
``ctx.changes``, log lines in ``ctx.log_lines`` (summarised by Drain3 like Loki's), metrics in
``ctx.metrics`` and facts in ``ctx.findings``, which become signals:

- ``recent_deploy``: a sync or deploy pipeline finished inside the analysis window (with a crash loop it
  points at the change, like a Kubernetes rollout does);
- ``gitops_out_of_sync``: the live state differs from Git, e.g. someone changed it by hand;
- ``gitops_degraded`` / ``gitops_sync_failed``; ``pipeline_failed``; ``dynatrace_problem``.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..config import CollectorConfig, KubernetesConfig
from ..httpclient import build_client
from ..models import Alert, Change, Finding, IncidentContext, MetricSummary, Target
from ..notify.message import fill
from .base import Window


class SourceError(Exception):
    pass


def _ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value / 1000 if value > 1e12 else value, UTC)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _context(alert: Alert, target: Target) -> dict[str, Any]:
    t = target.model_dump(mode="json")
    return {"target": t, "labels": dict(alert.labels), "alert": alert.model_dump(mode="json"),
            "namespace": t.get("namespace"), "workload": t.get("workload") or t.get("service")}


def _matches(names: list[str] | str | None, value: str | None) -> bool:
    if not names:
        return False
    if names == "*" or names == ["*"]:
        return True
    return value in (names if isinstance(names, list) else [names])


class ExternalCollector:
    def __init__(self, cfg: CollectorConfig, kubernetes: KubernetesConfig | None = None,
                 client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = cfg.name
        self.kubernetes = kubernetes
        self._client = client

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            try:
                self._client = build_client(self.cfg.auth, timeout=self.cfg.timeout_s)
            except RuntimeError as exc:
                raise SourceError(str(exc)) from exc
        return self._client

    def _token(self, what: str = "token") -> str:
        name = self.cfg.token_env
        value = os.environ.get(name) if name else None
        if not value:
            raise SourceError(f"{what}: {'environment variable ' + name + ' is not set' if name else 'token_env'}")
        return value

    def _url(self, default: str | None = None) -> str:
        url = self.cfg.url or default
        if not url:
            raise SourceError("url is not set")
        return url.rstrip("/")

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        c = self.cfg
        if c.namespaces and target.namespace not in c.namespaces:
            return
        if c.workloads and (target.workload or target.service) not in c.workloads:
            return
        params = fill(c.params, _context(alert, target))
        try:
            await getattr(self, f"_{c.kind}")(params, target, window, ctx)
        except _Skip:
            return
        except (SourceError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            ctx.errors.append(f"{c.name} ({c.kind}): {str(exc)[:300] or type(exc).__name__}")

    @staticmethod
    def _need(params: dict[str, Any], *keys: str) -> list[Any]:
        values = [params.get(k) for k in keys]
        if any(v in (None, "") for v in values):
            raise _Skip  # e.g. no workload in this incident: nothing to look up
        return values

    def _since(self, window: Window) -> datetime:
        return window.end - timedelta(minutes=self.cfg.lookback_minutes)

    # --- GitOps ------------------------------------------------------------------------------------

    async def _argocd(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (app,) = self._need(p, "application")
        url = self._url()
        query = {"appNamespace": p["app_namespace"]} if p.get("app_namespace") else None
        resp = await self.client.get(f"{url}/api/v1/applications/{quote(str(app), safe='')}", params=query,
                                     headers={"Authorization": f"Bearer {self._token('argo cd token')}"})
        if resp.status_code in (403, 404):
            return  # no application by that name (Argo CD answers 403 for apps the token cannot see)
        resp.raise_for_status()
        status = resp.json().get("status", {})
        since = self._since(window)
        for h in status.get("history") or []:
            at = _ts(h.get("deployedAt"))
            if at and at >= since:
                rev = str(h.get("revision") or "")[:10]
                src = h.get("source") or {}
                where = src.get("path") or src.get("chart") or src.get("repoURL", "")
                ctx.changes.append(Change(at=at, source="argocd", revision=rev,
                                          description=f"Argo CD synced {app} to {rev} ({where})"))
                if at >= window.start:
                    ctx.findings.append(Finding(source="argocd", kind="recent_deploy", weight=0.5,
                                                detail=f"{app} synced to {rev} at {at.isoformat()}",
                                                data={"revision": rev}))
        sync = (status.get("sync") or {}).get("status")
        health = (status.get("health") or {}).get("status")
        if sync == "OutOfSync":
            ctx.findings.append(Finding(source="argocd", kind="gitops_out_of_sync", weight=0.4,
                                        detail=f"{app} is OutOfSync: the live state differs from Git "
                                               "(changed outside Git, or a sync is pending)"))
        if health in ("Degraded", "Missing"):
            ctx.findings.append(Finding(source="argocd", kind="gitops_degraded", weight=0.4,
                                        detail=f"{app} health is {health}"))
        op = status.get("operationState") or {}
        if op.get("phase") in ("Failed", "Error"):
            ctx.findings.append(Finding(source="argocd", kind="gitops_sync_failed", weight=0.5,
                                        detail=f"last sync of {app} {op.get('phase')}: {str(op.get('message'))[:200]}"))

    async def _flux(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        name, namespace = self._need(p, "name", "namespace")
        kind = str(p.get("kind", "Kustomization"))
        group, version, plural = {"Kustomization": ("kustomize.toolkit.fluxcd.io", "v1", "kustomizations"),
                                  "HelmRelease": ("helm.toolkit.fluxcd.io", "v2", "helmreleases")}.get(
            kind, (None, None, None))
        if group is None:
            raise SourceError(f"flux kind {kind!r}: Kustomization or HelmRelease")

        def get() -> dict[str, Any]:
            from kubernetes import client, config  # noqa: PLC0415
            from kubernetes.client.exceptions import ApiException  # noqa: PLC0415

            k = self.kubernetes
            if k is not None and k.in_cluster:
                config.load_incluster_config()
                api_client = client.ApiClient()
            else:
                api_client = config.new_client_from_config(k.kubeconfig if k else None,
                                                           context=k.context if k else None)
            try:
                return client.CustomObjectsApi(api_client).get_namespaced_custom_object(
                    group, version, namespace, plural, name)
            except ApiException as exc:
                if exc.status == 404:
                    return {}
                raise SourceError(f"{kind} {namespace}/{name}: HTTP {exc.status}") from exc

        obj = await asyncio.to_thread(get)
        status = obj.get("status") or {}
        since = self._since(window)
        for h in status.get("history") or []:  # HelmRelease v2
            at = _ts(h.get("lastDeployed") or h.get("firstDeployed"))
            if at and at >= since:
                ver = h.get("chartVersion") or h.get("appVersion") or ""
                ctx.changes.append(Change(at=at, source="flux", revision=str(ver),
                                          description=f"Flux released {name} chart {ver} ({h.get('status', '')})"))
                if at >= window.start:
                    ctx.findings.append(Finding(source="flux", kind="recent_deploy", weight=0.5,
                                                detail=f"HelmRelease {name} {ver} deployed at {at.isoformat()}"))
        ready = next((c for c in status.get("conditions") or [] if c.get("type") == "Ready"), None)
        if ready:
            at = _ts(ready.get("lastTransitionTime"))
            rev = status.get("lastAppliedRevision") or ""
            if kind == "Kustomization" and at and at >= since and ready.get("status") == "True":
                ctx.changes.append(Change(at=at, source="flux", revision=str(rev)[:40],
                                          description=f"Flux applied {name} at {rev}"))
            if ready.get("status") == "False":
                ctx.findings.append(Finding(source="flux", kind="gitops_sync_failed", weight=0.5,
                                            detail=f"{kind} {name} not ready: {str(ready.get('message'))[:200]}"))

    # --- logs ----------------------------------------------------------------------------------------

    async def _splunk(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (query,) = self._need(p, "query")
        spl = str(query).strip()
        if not spl.startswith(("search ", "|")):
            spl = f"search {spl}"
        spl += f" | head {self.cfg.max_lines} | fields _raw"
        headers = {"Authorization": f"Bearer {self._token('splunk token')}"} if self.cfg.token_env else {}
        resp = await self.client.post(f"{self._url()}/services/search/v2/jobs/export", headers=headers,
                                      data={"search": spl, "output_mode": "json",
                                            "earliest_time": _iso(window.start), "latest_time": _iso(window.end)})
        resp.raise_for_status()
        lines = []
        for row in resp.text.splitlines():
            try:
                raw = (json.loads(row).get("result") or {}).get("_raw")
            except json.JSONDecodeError:
                continue
            if raw:
                lines.append(str(raw))
        ctx.log_lines.extend(reversed(lines))  # export returns newest first

    def _datadog_headers(self) -> dict[str, str]:
        app = os.environ.get(self.cfg.app_key_env or "") if self.cfg.app_key_env else None
        if not app:
            raise SourceError("datadog needs app_key_env (application key) and token_env (API key)")
        return {"DD-API-KEY": self._token("datadog API key"), "DD-APPLICATION-KEY": app}

    async def _datadog(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        url = self._url("https://api.datadoghq.com")
        headers = self._datadog_headers()
        query = p.get("logs_query")
        if query is None and target.namespace and (target.workload or target.service):
            query = f"kube_namespace:{target.namespace} kube_deployment:{target.workload or target.service}"
        if query:
            body = {"filter": {"query": query, "from": _iso(window.start), "to": _iso(window.end)},
                    "sort": "-timestamp", "page": {"limit": min(self.cfg.max_lines, 1000)}}
            resp = await self.client.post(f"{url}/api/v2/logs/events/search", json=body, headers=headers)
            resp.raise_for_status()
            msgs = [str((d.get("attributes") or {}).get("message", "")) for d in resp.json().get("data", [])]
            ctx.log_lines.extend(m for m in reversed(msgs) if m)
        for name, q in (p.get("metrics") or {}).items():
            if not q:
                continue
            resp = await self.client.get(f"{url}/api/v1/query", headers=headers, params={
                "from": int(window.start.timestamp()), "to": int(window.end.timestamp()), "query": q})
            resp.raise_for_status()
            series = resp.json().get("series") or []
            points = [v for s in series[:1] for _, v in s.get("pointlist", []) if v is not None]
            if points:
                ctx.metrics.append(MetricSummary(name=f"datadog: {name}", query=str(q), last=points[-1],
                                                 max=max(points), min=min(points)))

    async def _dynatrace(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        url = self._url()
        headers = {"Authorization": f"Api-Token {self._token('dynatrace token')}"}
        query = p.get("logs_query")
        if query is None and target.namespace and target.workload:
            query = f'k8s.namespace.name="{target.namespace}" AND k8s.deployment.name="{target.workload}"'
        if query:
            resp = await self.client.get(f"{url}/api/v2/logs/search", headers=headers, params={
                "query": query, "from": _iso(window.start), "to": _iso(window.end),
                "limit": self.cfg.max_lines, "sort": "-timestamp"})
            resp.raise_for_status()
            msgs = [str(r.get("content", "")) for r in resp.json().get("results", [])]
            ctx.log_lines.extend(m for m in reversed(msgs) if m)
        selector = p.get("entity_selector")
        name = (target.workload or target.service or target.host or "").lower()
        params = {"from": _iso(window.start - timedelta(hours=1)), "problemSelector": 'status("open")',
                  "pageSize": 50}
        if selector:
            params["entitySelector"] = selector
        resp = await self.client.get(f"{url}/api/v2/problems", headers=headers, params=params)
        resp.raise_for_status()
        for pr in resp.json().get("problems", []):
            affected = " ".join(str(e.get("name", "")) for e in pr.get("affectedEntities") or []).lower()
            if not selector and name and name not in affected and name not in str(pr.get("title", "")).lower():
                continue
            root = (pr.get("rootCauseEntity") or {}).get("name")
            ctx.findings.append(Finding(source="dynatrace", kind="dynatrace_problem", weight=0.5,
                                        detail=f"{pr.get('displayId', '')} {pr.get('title', '')} "
                                               f"({pr.get('severityLevel', '')})"
                                               + (f", root cause entity {root}" if root else ""),
                                        data={"problem": pr.get("problemId")}))

    # --- CI/CD runs --------------------------------------------------------------------------------

    def _runs(self, source: str, runs: list[dict[str, Any]], p: dict[str, Any], window: Window,
              ctx: IncidentContext) -> None:
        """runs: {name, number, result, at, revision, url, branch}. Newest first, at most 5 as changes."""
        since = self._since(window)
        kept = sorted((r for r in runs if r["at"] and r["at"] >= since), key=lambda r: r["at"], reverse=True)
        for r in kept[:5]:
            ctx.changes.append(Change(at=r["at"], source=source, revision=(r.get("revision") or "")[:10] or None,
                                      description=f"{source} {r['name']} #{r['number']} {r['result']}"
                                                  + (f" on {r['branch']}" if r.get("branch") else "")
                                                  + (f" {r['url']}" if r.get("url") else "")))
        deploy = p.get("deploy")
        for r in kept:
            ok = str(r["result"]).lower() in ("success", "succeeded")
            if ok and r["at"] >= window.start and _matches(deploy, r["name"]):
                ctx.findings.append(Finding(source=source, kind="recent_deploy", weight=0.5,
                                            detail=f"deploy {r['name']} #{r['number']} finished at "
                                                   f"{r['at'].isoformat()}", data={"run": r.get("url")}))
                break
        failed = next((r for r in kept if str(r["result"]).lower() in ("failure", "failed")), None)
        if failed is not None:
            ctx.findings.append(Finding(source=source, kind="pipeline_failed", weight=0.3,
                                        detail=f"{failed['name']} #{failed['number']} failed at "
                                               f"{failed['at'].isoformat()}", data={"run": failed.get("url")}))

    async def _github_actions(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (repo,) = self._need(p, "repo")
        api = self._url("https://api.github.com")
        path = f"/repos/{repo}/actions/runs"
        if p.get("workflow"):
            path = f"/repos/{repo}/actions/workflows/{p['workflow']}/runs"
        headers = {"Accept": "application/vnd.github+json"}
        if self.cfg.token_env:
            headers["Authorization"] = f"Bearer {self._token('github token')}"
        params = {"per_page": 30, "created": f">={_iso(self._since(window))}"}
        if p.get("branch"):
            params["branch"] = p["branch"]
        resp = await self.client.get(f"{api}{path}", params=params, headers=headers)
        resp.raise_for_status()
        runs = [{"name": r.get("name"), "number": r.get("run_number"), "at": _ts(r.get("updated_at")),
                 "result": r.get("conclusion") or r.get("status"), "revision": r.get("head_sha"),
                 "url": r.get("html_url"), "branch": r.get("head_branch")}
                for r in resp.json().get("workflow_runs", [])]
        self._runs("github-actions", runs, p, window, ctx)

    async def _gitlab_ci(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (project,) = self._need(p, "project")
        url = self._url("https://gitlab.com")
        headers = {"PRIVATE-TOKEN": self._token("gitlab token")} if self.cfg.token_env else {}
        params = {"updated_after": _iso(self._since(window)), "per_page": 30, "order_by": "updated_at"}
        if p.get("ref"):
            params["ref"] = p["ref"]
        resp = await self.client.get(f"{url}/api/v4/projects/{quote(str(project), safe='')}/pipelines",
                                     params=params, headers=headers)
        resp.raise_for_status()
        name = str(p.get("name") or project)
        runs = [{"name": name, "number": r.get("id"), "at": _ts(r.get("updated_at")), "result": r.get("status"),
                 "revision": r.get("sha"), "url": r.get("web_url"), "branch": r.get("ref")} for r in resp.json()]
        self._runs("gitlab-ci", runs, p, window, ctx)

    async def _jenkins(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (job,) = self._need(p, "job")
        url = self._url()
        path = "/job/" + "/job/".join(quote(part, safe="") for part in str(job).strip("/").split("/"))
        resp = await self.client.get(f"{url}{path}/api/json",
                                     params={"tree": "builds[number,result,timestamp,duration,url]{0,30}"})
        resp.raise_for_status()
        runs = []
        for b in resp.json().get("builds", []):
            start = _ts(b.get("timestamp"))
            end = start + timedelta(milliseconds=b.get("duration") or 0) if start else None
            runs.append({"name": str(job), "number": b.get("number"), "at": end,
                         "result": b.get("result") or "RUNNING", "url": b.get("url")})
        self._runs("jenkins", runs, p, window, ctx)

    async def _azure_devops(self, p: dict[str, Any], target: Target, window: Window, ctx: IncidentContext) -> None:
        (project,) = self._need(p, "project")
        org = self._url()
        import base64  # noqa: PLC0415

        auth = "Basic " + base64.b64encode(f":{self._token('azure devops PAT')}".encode()).decode()
        params: dict[str, Any] = {"minTime": _iso(self._since(window)), "$top": 30, "api-version": "7.1",
                                  "queryOrder": "finishTimeDescending"}
        if p.get("definitions"):
            defs = p["definitions"]
            params["definitions"] = ",".join(str(d) for d in (defs if isinstance(defs, list) else [defs]))
        resp = await self.client.get(f"{org}/{quote(str(project), safe='')}/_apis/build/builds", params=params,
                                     headers={"Authorization": auth})
        resp.raise_for_status()
        runs = [{"name": (b.get("definition") or {}).get("name", ""), "number": b.get("buildNumber"),
                 "at": _ts(b.get("finishTime") or b.get("startTime")), "result": b.get("result") or b.get("status"),
                 "revision": b.get("sourceVersion"),
                 "branch": str(b.get("sourceBranch", "")).removeprefix("refs/heads/"),
                 "url": ((b.get("_links") or {}).get("web") or {}).get("href")} for b in resp.json().get("value", [])]
        self._runs("azure-devops", runs, p, window, ctx)


class _Skip(Exception):  # noqa: N818 - control flow, not an error
    pass
