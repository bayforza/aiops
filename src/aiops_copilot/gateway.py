"""Per-model usage from the LLM gateway's Prometheus metrics (Agentgateway, ADR 0008).

The gateway sits in front of every model, so its metrics count all model traffic: the copilot's own calls,
HolmesGPT's and anyone else's that go through it. Only a handful of series are read:

- agentgateway_gen_ai_client_token_usage (histogram, label gen_ai_token_type: input/output/...)
- agentgateway_gen_ai_server_request_duration (histogram; failed calls carry error_type)
- agentgateway_gen_ai_client_cost_usd_total (counter, when the gateway has a cost catalog)

Values are cumulative since the gateway started; the UI says so.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import httpx

from .config import GatewayConfig

TOKENS = "agentgateway_gen_ai_client_token_usage"
DURATION = "agentgateway_gen_ai_server_request_duration"
COST = "agentgateway_gen_ai_client_cost_usd_total"

_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def parse_samples(text: str) -> list[tuple[str, dict[str, str], float]]:
    """Prometheus / OpenMetrics text format → (name, labels, value). Comments and bad lines are skipped."""
    out: list[tuple[str, dict[str, str], float]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        labels = {k: v.replace('\\"', '"').replace("\\\\", "\\") for k, v in _LABEL.findall(m.group(2) or "")}
        out.append((m.group(1), labels, value))
    return out


def _model(labels: dict[str, str]) -> str:
    return labels.get("gen_ai_request_model") or labels.get("gen_ai_response_model") or "unknown"


def usage(text: str) -> list[dict[str, Any]]:
    """Aggregate the gateway's metrics per requested model."""
    rows: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "requests": 0.0, "errors": 0.0, "input_tokens": 0.0, "output_tokens": 0.0, "duration_s": 0.0,
        "ok_requests": 0.0, "cost_usd": None, "providers": set()})
    for name, labels, value in parse_samples(text):
        if not name.startswith((TOKENS, DURATION, COST)):
            continue
        r = rows[_model(labels)]
        if labels.get("gen_ai_system"):
            r["providers"].add(labels["gen_ai_system"])
        if name == f"{TOKENS}_sum":
            kind = labels.get("gen_ai_token_type", "")
            if kind == "input":
                r["input_tokens"] += value
            elif kind == "output":
                r["output_tokens"] += value
        elif name == f"{DURATION}_count":
            r["requests"] += value
            if labels.get("error_type"):
                r["errors"] += value
            else:
                r["ok_requests"] += value
        elif name == f"{DURATION}_sum" and not labels.get("error_type"):
            r["duration_s"] += value
        elif name == COST:
            r["cost_usd"] = (r["cost_usd"] or 0.0) + value
    out = []
    for model, r in rows.items():
        req = int(r["requests"])
        out.append({
            "model": model,
            "providers": sorted(r["providers"]),
            "requests": req,
            "errors": int(r["errors"]),
            "error_rate": round(r["errors"] / r["requests"], 3) if r["requests"] else None,
            "input_tokens": int(r["input_tokens"]),
            "output_tokens": int(r["output_tokens"]),
            "avg_latency_ms": round(r["duration_s"] / r["ok_requests"] * 1000) if r["ok_requests"] else None,
            "cost_usd": round(r["cost_usd"], 4) if r["cost_usd"] is not None else None,
        })
    return sorted(out, key=lambda x: (-x["requests"], x["model"]))


async def fetch_usage(cfg: GatewayConfig, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """What the Models page shows. Never raises: an unreachable gateway is reported, not fatal."""
    base: dict[str, Any] = {"enabled": cfg.enabled, "url": cfg.url, "models": []}
    if not cfg.enabled or not cfg.metrics_url:
        return base
    own = client is None
    client = client or httpx.AsyncClient(timeout=cfg.timeout_s)
    try:
        resp = await client.get(cfg.metrics_url)
        resp.raise_for_status()
        base["models"] = usage(resp.text)
    except (httpx.HTTPError, ValueError) as exc:
        base["error"] = f"gateway metrics unreachable: {type(exc).__name__}"
    finally:
        if own:
            await client.aclose()
    return base
