"""Elasticsearch, OpenSearch and Graylog as log sources (next to or instead of Loki).

The lines found go through the same Drain3 summary as Loki lines, so the prompt stays small. Read-only:
only the search APIs are called. Give the copilot a read-only role on the log indices / streams.
"""

from __future__ import annotations

import httpx

from ..config import LogSearchConfig
from ..models import Alert, IncidentContext, Target
from .base import Window


def _lucene_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class LogSearchCollector:
    def __init__(self, cfg: LogSearchConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = cfg.kind
        self.client = client or httpx.AsyncClient(timeout=20)

    def query_string(self, target: Target) -> str | None:
        clauses = []
        for fields, value in ((self.cfg.namespace_fields, target.namespace),
                              (self.cfg.workload_fields, target.workload or target.service),
                              (self.cfg.host_fields, None if target.namespace else (target.host or target.vm))):
            if value:
                clauses.append("(" + " OR ".join(f"{f}:{_lucene_quote(value)}" for f in fields) + ")")
        return " AND ".join(clauses) if clauses else None

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        q = self.query_string(target)
        if not q:
            return
        try:
            lines = await (self._graylog(q, window) if self.cfg.kind == "graylog" else self._elastic(q, window))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            ctx.errors.append(f"{self.name}: {exc}")
            return
        ctx.log_lines.extend(lines)

    async def _elastic(self, q: str, window: Window) -> list[str]:
        body = {
            "size": self.cfg.max_lines,
            "sort": [{self.cfg.time_field: "desc"}],
            "_source": [self.cfg.message_field, self.cfg.time_field],
            "query": {"bool": {"filter": [
                {"query_string": {"query": q}},
                {"range": {self.cfg.time_field: {"gte": window.start.isoformat(), "lte": window.end.isoformat()}}},
            ]}},
        }
        resp = await self.client.post(f"{self.cfg.url.rstrip('/')}/{self.cfg.index}/_search", json=body)
        resp.raise_for_status()
        hits = resp.json().get("hits", {}).get("hits", [])
        out = []
        for h in reversed(hits):  # oldest first, like Loki
            src = h.get("_source", {})
            msg = src
            for part in self.cfg.message_field.split("."):
                msg = msg.get(part, "") if isinstance(msg, dict) else ""
            if msg:
                out.append(str(msg))
        return out

    async def _graylog(self, q: str, window: Window) -> list[str]:
        params = {"query": q, "from": window.start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                  "to": window.end.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "limit": self.cfg.max_lines,
                  "fields": self.cfg.message_field, "sort": "timestamp:desc"}
        if self.cfg.index and "*" not in self.cfg.index:
            params["filter"] = f"streams:{self.cfg.index}"
        resp = await self.client.get(f"{self.cfg.url.rstrip('/')}/api/search/universal/absolute", params=params,
                                     headers={"Accept": "application/json", "X-Requested-By": "aiops-copilot"})
        resp.raise_for_status()
        msgs = resp.json().get("messages", [])
        return [str(m.get("message", {}).get(self.cfg.message_field, "")) for m in reversed(msgs)
                if m.get("message", {}).get(self.cfg.message_field)]
