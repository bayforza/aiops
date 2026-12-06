"""Network: interface errors and drops, TCP retransmits, DNS failures and unreachable endpoints.

Everything comes from metrics that most clusters already scrape: node_exporter (interfaces, TCP),
CoreDNS, blackbox_exporter (probe_success) and kube-state-metrics (node conditions). Read-only queries
through the same Prometheus client as the metrics collector.
"""

from __future__ import annotations

import httpx

from ..config import NetworkConfig
from ..models import Alert, Finding, IncidentContext, Target
from .base import Window, _quoted_regex_literal
from .prometheus import PrometheusCollector, with_labels


class NetworkCollector:
    name = "network"

    def __init__(self, cfg: NetworkConfig, prometheus: PrometheusCollector):
        self.cfg = cfg
        self.prom = prometheus

    async def _max(self, query: str, window: Window) -> float | None:
        values = await self.prom._range(with_labels(query, self.prom.labels), window)
        return max(values) if values else None

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        node = alert.labels.get("node") or target.host
        inst = f'instance=~"{_quoted_regex_literal(node)}(:.*)?"' if node else ""
        checks: list[tuple[str, str, float, str]] = [
            ("network_errors",
             f"sum(rate(node_network_receive_errs_total{{{inst}}}[5m]) + rate(node_network_transmit_errs_total"
             f"{{{inst}}}[5m]) + rate(node_network_receive_drop_total{{{inst}}}[5m]))",
             self.cfg.error_rate_threshold, "interface errors and drops per second{where}: {v:.1f}"),
            ("tcp_retransmits",
             f"sum(rate(node_netstat_Tcp_RetransSegs{{{inst}}}[5m])) / "
             f"sum(rate(node_netstat_Tcp_OutSegs{{{inst}}}[5m]))",
             self.cfg.retransmit_ratio_threshold, "TCP retransmit ratio{where}: {v:.1%}"),
            ("dns_failures",
             "sum(rate(coredns_dns_responses_total{rcode=~\"SERVFAIL|REFUSED\"}[5m])) / "
             "sum(rate(coredns_dns_responses_total[5m]))",
             self.cfg.dns_servfail_ratio_threshold, "CoreDNS SERVFAIL/REFUSED ratio: {v:.1%}"),
        ]
        if node:
            checks.append(("node_not_ready",
                           f'max(kube_node_status_condition{{node="{node}",condition="Ready",status!="true"}})',
                           0.5, "node {node} is not Ready"))
        if target.service:
            svc = _quoted_regex_literal(target.service)
            checks.append(("endpoint_unreachable", f'1 - min(probe_success{{job=~".*{svc}.*"}})', 0.5,
                           "blackbox probe for {service} failing"))
        where = f" on {node}" if node else ""
        for kind, query, threshold, text in checks:
            try:
                v = await self._max(query, window)
            except (httpx.HTTPError, ValueError) as exc:
                ctx.errors.append(f"network:{kind}: {exc}")
                continue
            if v is not None and v >= threshold:
                weight = 0.9 if kind == "node_not_ready" else 0.7
                ctx.findings.append(Finding(source=self.name, kind=kind, weight=weight,
                                            detail=text.format(v=v, where=where, node=node, service=target.service)))
