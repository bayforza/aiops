"""Post-action verification: did the fix really work? The answer is what the copilot learns from.

    fix applied (operator clicks "Fix applied", or the copilot's pull request is merged)
        -> watch for verification.window_hours (24 h by default)
        -> the same problem fires again (same alert group key)        => failed
        -> window over, the alert resolved and nothing came back       => worked
        -> window over, but the alert is still firing                  => failed (require_resolved)

"worked" and "failed" are written to the knowledge base (knowledge.py) under the incident's signature.
After ``knowledge.min_verified`` verified successes the copilot answers that problem from memory without
asking any model; a later failure counts against it. Verified incidents also become LoRA training
examples (training.py). Every step is in the audit log.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any

import httpx

from .config import VerificationConfig
from .models import Incident, utcnow

log = logging.getLogger("aiops.verify")
_PR = re.compile(r"https://github\.com/(?P<repo>[^/]+/[^/]+)/pull/(?P<n>\d+)")


class Verifier:
    def __init__(self, cfg: VerificationConfig, store: Any, correlator: Any = None, knowledge: Any = None,
                 audit: Any = None, github_token_env: str = "GITHUB_TOKEN", client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.store = store
        self.correlator = correlator
        self.knowledge = knowledge
        self.audit = audit
        self.github_token_env = github_token_env
        self.client = client or httpx.AsyncClient(timeout=15)

    def _audit(self, event: str, incident_id: str, **data: Any) -> None:
        if self.audit:
            self.audit.append(event, incident_id, **data)

    def group_key(self, inc: Incident) -> str | None:
        g = self.store.group_for_incident(inc.id)
        if g is not None:
            return g.key
        return self.correlator.key_for(inc.alert) if self.correlator is not None else None

    def start(self, inc: Incident, by: str, source: str = "operator", at: datetime | None = None,
              note: str = "") -> Incident:
        """The fix was applied: open the verification window."""
        at = at or utcnow()
        inc.verification = {
            "status": "watching", "applied_at": at.isoformat(),
            "until": (at + timedelta(hours=self.cfg.window_hours)).isoformat(),
            "applied_by": by, "source": source, "note": note[:500], "group_key": self.group_key(inc),
            "checks": [],
        }
        self.store.save_incident(inc)
        self._audit("fix_applied", inc.id, by=by, source=source, window_hours=self.cfg.window_hours)
        return inc

    async def _merged_at(self, url: str) -> datetime | None:
        m = _PR.match(url or "")
        if not m:
            return None
        token = os.environ.get(self.github_token_env)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = await self.client.get(f"https://api.github.com/repos/{m['repo']}/pulls/{m['n']}", headers=headers)
        resp.raise_for_status()
        merged = resp.json().get("merged_at")
        return datetime.fromisoformat(merged.replace("Z", "+00:00")) if merged else None

    async def check_once(self, now: datetime | None = None) -> list[Incident]:
        """One pass over recent incidents. Returns the incidents whose verification finished."""
        now = now or utcnow()
        finished = []
        for inc in self.store.incidents(limit=2000):
            v = inc.verification
            if v is None:
                if self.cfg.detect_merged_prs and now - inc.created_at < timedelta(days=7):
                    pr = next((a.url for a in inc.actions if a.kind == "pull_request" and a.url), None)
                    if pr:
                        try:
                            merged = await self._merged_at(pr)
                        except httpx.HTTPError as exc:
                            log.warning("PR state for %s: %s", inc.id, exc)
                            merged = None
                        if merged:
                            self.start(inc, by="github", source="pull_request_merged", at=merged, note=pr)
                continue
            if v.get("status") != "watching":
                continue
            done = await self._evaluate(inc, now)
            if done:
                finished.append(inc)
        return finished

    async def _evaluate(self, inc: Incident, now: datetime) -> bool:
        v = inc.verification
        applied = datetime.fromisoformat(v["applied_at"])
        until = datetime.fromisoformat(v["until"])
        key = v.get("group_key")
        came_back = []
        if key and self.correlator is not None:
            came_back = [g for g in self.correlator.recurred(key, applied) if g.incident_id != inc.id]
        if came_back:
            first = min(came_back, key=lambda g: g.first_seen)
            return await self._finish(inc, "failed", f"the problem came back at {first.first_seen.isoformat()} "
                                                     f"(group {first.id})", now)
        if now < until:
            v["checks"] = [*v.get("checks", []), {"at": now.isoformat(), "result": "no recurrence"}][-50:]
            self.store.save_incident(inc)
            return False
        group = self.store.group_for_incident(inc.id)
        resolved = inc.status == "resolved" or (group is not None and group.status == "resolved")
        if self.cfg.require_resolved and not resolved:
            return await self._finish(inc, "failed", "the alert was still firing at the end of the window", now)
        return await self._finish(inc, "worked", f"no recurrence for {self.cfg.window_hours:g} h after the fix", now)

    async def _finish(self, inc: Incident, status: str, reason: str, now: datetime) -> bool:
        inc.verification.update({"status": status, "reason": reason, "finished_at": now.isoformat()})
        learned = None
        if self.knowledge is not None:
            try:
                learned = await self.knowledge.learn(inc, status)
            except Exception as exc:  # noqa: BLE001 - keep the verdict even if learning fails
                log.warning("learning from %s failed: %s", inc.id, exc)
        if learned:
            ok, bad = self.knowledge.successes(learned)
            inc.verification["learned"] = {"signature": learned["signature"], "worked": ok, "failed": bad,
                                           "trusted": self.knowledge.trusted(learned)}
        self.store.save_incident(inc)
        self._audit("fix_verified", inc.id, status=status, reason=reason,
                    learned=inc.verification.get("learned"))
        return True
