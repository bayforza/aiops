"""Recent commits in application and infrastructure repositories on GitHub or GitLab.

The GitOps repository is read from its local clone (changes.py). Other repositories, such as the
application's source or the Terraform/Ansible code, are read through the hosting API with a read-only
token: "what changed in this service's code before the alert?".
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from urllib.parse import quote

import httpx

from ..config import GitRepo
from ..models import Alert, Change, IncidentContext, Target
from .base import Window


class RemoteGitCollector:
    name = "git-remote"

    def __init__(self, repos: list[GitRepo], lookback: timedelta = timedelta(hours=24),
                 client: httpx.AsyncClient | None = None):
        self.repos = repos
        self.lookback = lookback
        self.client = client or httpx.AsyncClient(timeout=15)

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        since = window.end - self.lookback
        names = {x for x in (target.workload, target.service, target.vm, target.database) if x}
        for repo in self.repos:
            if repo.workloads and not names & set(repo.workloads):
                continue
            try:
                commits = await (self._github(repo, since) if repo.kind == "github" else self._gitlab(repo, since))
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                ctx.errors.append(f"git-remote/{repo.repo}: {exc}")
                continue
            ctx.changes.extend(commits[:5])

    def _headers(self, repo: GitRepo, gitlab: bool = False) -> dict[str, str]:
        token = os.environ.get(repo.token_env) if repo.token_env else None
        if not token:
            return {}
        return {"PRIVATE-TOKEN": token} if gitlab else {"Authorization": f"Bearer {token}"}

    async def _github(self, repo: GitRepo, since: datetime) -> list[Change]:
        base = (repo.url or "https://api.github.com").rstrip("/")
        params = {"since": since.isoformat(), "per_page": 10, **({"sha": repo.branch} if repo.branch else {})}
        resp = await self.client.get(f"{base}/repos/{repo.repo}/commits", params=params, headers=self._headers(repo))
        resp.raise_for_status()
        out = []
        for c in resp.json():
            info = c.get("commit", {})
            subject = (info.get("message") or "").splitlines()[0][:160] if info.get("message") else ""
            at = (info.get("committer") or {}).get("date")
            out.append(Change(at=datetime.fromisoformat(at.replace("Z", "+00:00")) if at else None, source="git",
                              revision=c.get("sha", "")[:10],
                              description=f"{repo.repo} commit {c.get('sha', '')[:10]}: {subject}"))
        return out

    async def _gitlab(self, repo: GitRepo, since: datetime) -> list[Change]:
        base = (repo.url or "https://gitlab.com").rstrip("/")
        params = {"since": since.isoformat(), "per_page": 10, **({"ref_name": repo.branch} if repo.branch else {})}
        resp = await self.client.get(f"{base}/api/v4/projects/{quote(repo.repo, safe='')}/repository/commits",
                                     params=params, headers=self._headers(repo, gitlab=True))
        resp.raise_for_status()
        out = []
        for c in resp.json():
            at = c.get("committed_date")
            out.append(Change(at=datetime.fromisoformat(at.replace("Z", "+00:00")) if at else None, source="git",
                              revision=str(c.get("short_id", "")),
                              description=f"{repo.repo} commit {c.get('short_id', '')}: {c.get('title', '')[:160]}"))
        return out
