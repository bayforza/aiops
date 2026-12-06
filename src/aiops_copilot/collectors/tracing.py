"""Traces from Grafana Tempo or Jaeger: which operation of the alert's service fails, and where.

Error traces of the service in the analysis window are condensed per operation: how many failed, in which
service the failing span sits (the alert's own service or a dependency) and one error message. A failing
dependency becomes a ``trace_downstream_errors`` signal. Read-only search APIs only.
"""

from __future__ import annotations

import json
from collections import defaultdict

import httpx

from ..config import TracingConfig
from ..models import Alert, IncidentContext, Target, TraceSummary
from .base import Window


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(round(0.95 * (len(values) - 1))))]


class TracingCollector:
    def __init__(self, cfg: TracingConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.name = cfg.kind
        self.client = client or httpx.AsyncClient(timeout=20)

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        service = target.service or target.workload
        if not service:
            return
        try:
            traces = await (self._tempo(service, window) if self.cfg.kind == "tempo" else self._jaeger(service, window))
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            ctx.errors.append(f"{self.name}: {exc}")
            return
        ctx.traces.extend(traces)

    async def _tempo(self, service: str, window: Window) -> list[TraceSummary]:
        q = f'{{ resource.service.name = "{service}" && status = error }}'
        resp = await self.client.get(f"{self.cfg.url.rstrip('/')}/api/search",
                                     params={"q": q, "start": int(window.start.timestamp()),
                                             "end": int(window.end.timestamp()), "limit": self.cfg.limit,
                                             "spss": 3})
        resp.raise_for_status()
        groups: dict[tuple[str, str | None], dict] = defaultdict(lambda: {"n": 0, "durations": [], "sample": ""})
        traces = resp.json().get("traces", [])
        for t in traces:
            op = t.get("rootTraceName", "?")
            downstream = None
            for ss in t.get("spanSets", []) or ([t["spanSet"]] if t.get("spanSet") else []):
                for span in ss.get("spans", []):
                    attrs = {a.get("key"): next(iter((a.get("value") or {}).values()), None)
                             for a in span.get("attributes", [])}
                    svc = attrs.get("service.name") or attrs.get("resource.service.name")
                    if svc and svc != service:
                        downstream = svc
            g = groups[(op, downstream)]
            g["n"] += 1
            if t.get("durationMs") is not None:
                g["durations"].append(float(t["durationMs"]))
            g["sample"] = g["sample"] or f"trace {t.get('traceID', '')[:16]}"
        return [TraceSummary(source="tempo", service=service, operation=op, error_spans=g["n"], total=len(traces),
                             downstream=ds, sample=g["sample"], p95_ms=_p95(g["durations"]))
                for (op, ds), g in groups.items()]

    async def _jaeger(self, service: str, window: Window) -> list[TraceSummary]:
        resp = await self.client.get(f"{self.cfg.url.rstrip('/')}/api/traces",
                                     params={"service": service, "start": int(window.start.timestamp() * 1e6),
                                             "end": int(window.end.timestamp() * 1e6), "limit": self.cfg.limit,
                                             "tags": json.dumps({"error": "true"})})
        resp.raise_for_status()
        data = resp.json().get("data", [])
        groups: dict[tuple[str, str | None], dict] = defaultdict(lambda: {"n": 0, "durations": [], "sample": ""})
        for t in data:
            procs = {k: v.get("serviceName") for k, v in (t.get("processes") or {}).items()}
            spans = t.get("spans", [])
            root = min(spans, key=lambda s: s.get("startTime", 0)) if spans else {}
            op = root.get("operationName", "?")
            failing = [s for s in spans if any(tag.get("key") == "error" and str(tag.get("value")).lower() == "true"
                                               for tag in s.get("tags", []))]
            deepest = max(failing, key=lambda s: s.get("startTime", 0)) if failing else None
            downstream = procs.get(deepest.get("processID")) if deepest else None
            msg = ""
            for log in (deepest or {}).get("logs", []):
                for f in log.get("fields", []):
                    if f.get("key") in ("message", "error.object", "event"):
                        msg = msg or str(f.get("value"))[:160]
            g = groups[(op, downstream if downstream != service else None)]
            g["n"] += 1
            g["durations"].append(root.get("duration", 0) / 1000)
            g["sample"] = g["sample"] or msg
        return [TraceSummary(source="jaeger", service=service, operation=op, error_spans=g["n"], total=len(data),
                             downstream=ds, sample=g["sample"], p95_ms=_p95(g["durations"]))
                for (op, ds), g in groups.items()]
