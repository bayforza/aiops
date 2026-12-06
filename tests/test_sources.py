"""Sources beyond Kubernetes: hypervisors, databases, network, log search, traces and remote Git."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import respx

from aiops_copilot.collectors import (
    DatabaseCollector,
    LogSearchCollector,
    NetworkCollector,
    NutanixCollector,
    PrometheusCollector,
    RemoteGitCollector,
    TracingCollector,
    VMwareCollector,
    Window,
)
from aiops_copilot.config import (
    DatabaseConfig,
    DatabaseTarget,
    GitRepo,
    LogSearchConfig,
    NetworkConfig,
    NutanixConfig,
    TracingConfig,
    VMwareConfig,
)
from aiops_copilot.models import Alert, Category, IncidentContext, Target, utcnow
from aiops_copilot.pipeline import target_from_alert
from aiops_copilot.preprocess import detect_signals, deterministic_rca, render_context

NOW = utcnow()
WIN = Window(start=NOW - timedelta(minutes=30), end=NOW)


def collect(collector, alert: Alert, target: Target | None = None) -> IncidentContext:
    ctx = IncidentContext()
    asyncio.run(collector.collect(alert, target or target_from_alert(alert), WIN, ctx))
    return ctx


def rca(ctx: IncidentContext):
    return deterministic_rca(detect_signals(ctx, NOW))


def test_target_from_non_kubernetes_alert():
    t = target_from_alert(Alert(labels={"alertname": "HostDown", "instance": "db01.corp:9100", "vm": "db01"}))
    assert t.host == "db01.corp" and t.vm == "db01" and t.namespace is None


@respx.mock
def test_vmware_disconnected_host_and_full_datastore():
    base = "https://vc.test"
    respx.post(f"{base}/api/session").mock(return_value=httpx.Response(201, json="sess-1"))
    respx.get(f"{base}/api/vcenter/vm").mock(return_value=httpx.Response(200, json=[
        {"vm": "vm-1", "name": "app01", "power_state": "POWERED_ON", "cpu_count": 4, "memory_size_MiB": 8192}]))
    hosts = respx.get(f"{base}/api/vcenter/host").mock(return_value=httpx.Response(200, json=[
        {"host": "host-9", "name": "esx03", "connection_state": "NOT_RESPONDING", "power_state": "POWERED_ON"}]))
    respx.get(f"{base}/api/vcenter/datastore").mock(return_value=httpx.Response(200, json=[
        {"name": "ds-ssd-01", "capacity": 1000 * 2**30, "free_space": 20 * 2**30}]))
    ctx = collect(VMwareCollector(VMwareConfig(url=base, username="ro")),
                  Alert(labels={"alertname": "VMUnreachable", "vm": "app01", "esxi_host": "esx03"}))
    kinds = {f.kind for f in ctx.findings}
    assert kinds == {"host_disconnected", "disk_full"}
    assert hosts.calls[0].request.headers["vmware-api-session-id"] == "sess-1"
    assert rca(ctx).category == Category.INFRASTRUCTURE


@respx.mock
def test_nutanix_powered_off_vm_and_critical_alert():
    base = "https://prism.test:9440"
    respx.post(f"{base}/api/nutanix/v3/vms/list").mock(return_value=httpx.Response(200, json={"entities": [
        {"status": {"name": "erp01", "resources": {"power_state": "OFF", "host_reference": {"name": "ahv-2"}}}}]}))
    respx.post(f"{base}/api/nutanix/v3/hosts/list").mock(return_value=httpx.Response(200, json={"entities": []}))
    respx.get(f"{base}/PrismGateway/services/rest/v2.0/alerts").mock(return_value=httpx.Response(200, json={
        "entities": [{"severity": "kCritical", "message": "VM {vm_name} crashed", "context_types": ["vm_name"],
                      "context_values": ["erp01"]}]}))
    ctx = collect(NutanixCollector(NutanixConfig(url=base, username="viewer")),
                  Alert(labels={"alertname": "VMDown", "vm": "erp01"}))
    assert {f.kind for f in ctx.findings} == {"vm_powered_off", "hypervisor_alarm"}
    assert "erp01 crashed" in next(f.detail for f in ctx.findings if f.kind == "hypervisor_alarm")


def test_database_findings_from_catalog_views():
    answers = {"connections": [(0.97,)], "long_queries": [(3, 412.0, "UPDATE ledger SET ...")],
               "lock_waits": [(14,)], "replication_lag": [(2.0,)]}
    from aiops_copilot.collectors.database import PG_QUERIES
    by_sql = {sql: name for name, sql in PG_QUERIES.items()}
    seen = []

    def runner(sql, params):
        seen.append(sql)
        return answers[by_sql[sql]]

    db = DatabaseTarget(name="ledger-db", dsn="host=x", workloads=["ledger-api"])
    cfg = DatabaseConfig(enabled=True, targets=[db])
    ctx = collect(DatabaseCollector(cfg, runners={"ledger-db": runner}),
                  Alert(labels={"alertname": "HighLatency", "namespace": "core", "deployment": "ledger-api"}))
    assert {f.kind for f in ctx.findings} == {"db_connections_exhausted", "db_long_queries", "db_lock_waits"}
    assert all(s.lstrip().upper().startswith("SELECT") for s in seen)  # read-only catalog queries only
    assert rca(ctx).category == Category.DATABASE


@respx.mock
def test_network_findings_from_prometheus():
    def answer(request):
        q = request.url.params["query"]
        v = {"node_network": 12.0, "RetransSegs": 0.001, "coredns": 0.2, "kube_node_status_condition": 0}
        val = next((x for k, x in v.items() if k in q), 0)
        return httpx.Response(200, json={"data": {"result": [{"values": [[1, str(val)]]}]}})

    respx.get("http://prom.test/api/v1/query_range").mock(side_effect=answer)
    prom = PrometheusCollector("http://prom.test", labels={"cluster": "dc01"})
    ctx = collect(NetworkCollector(NetworkConfig(enabled=True), prom),
                  Alert(labels={"alertname": "TargetDown", "node": "worker-2"}))
    assert {f.kind for f in ctx.findings} == {"network_errors", "dns_failures"}
    assert rca(ctx).category == Category.NETWORK


@respx.mock
def test_elasticsearch_and_opensearch_lines():
    route = respx.post("http://es.test/logs-*/_search").mock(return_value=httpx.Response(200, json={"hits": {"hits": [
        {"_source": {"message": "ERROR connection refused to redis:6379"}},
        {"_source": {"message": "INFO started"}}]}}))
    cfg = LogSearchConfig(enabled=True, kind="opensearch", url="http://es.test")
    ctx = collect(LogSearchCollector(cfg), Alert(labels={"alertname": "X", "namespace": "shop", "deployment": "cart"}))
    assert ctx.log_lines == ["INFO started", "ERROR connection refused to redis:6379"]
    body = route.calls[0].request.content.decode()
    assert '\\"shop\\"' in body and '\\"cart\\"' in body


@respx.mock
def test_graylog_lines():
    respx.get("http://gl.test/api/search/universal/absolute").mock(return_value=httpx.Response(200, json={
        "messages": [{"message": {"message": "FATAL out of memory"}}]}))
    cfg = LogSearchConfig(enabled=True, kind="graylog", url="http://gl.test", index="")
    ctx = collect(LogSearchCollector(cfg), Alert(labels={"alertname": "X", "host": "erp01"}))
    assert ctx.log_lines == ["FATAL out of memory"]


@respx.mock
def test_tempo_downstream_errors_become_a_dependency():
    respx.get("http://tempo.test/api/search").mock(return_value=httpx.Response(200, json={"traces": [
        {"traceID": "abc123", "rootTraceName": "POST /pay", "durationMs": 1200, "spanSets": [{"spans": [
            {"attributes": [{"key": "service.name", "value": {"stringValue": "fraud-scorer"}}]}]}]},
        {"traceID": "def456", "rootTraceName": "POST /pay", "durationMs": 900, "spanSets": [{"spans": [
            {"attributes": [{"key": "service.name", "value": {"stringValue": "fraud-scorer"}}]}]}]}]}))
    ctx = collect(TracingCollector(TracingConfig(enabled=True, url="http://tempo.test")),
                  Alert(labels={"alertname": "HighErrorRate", "service": "payment-api"}))
    t = ctx.traces[0]
    assert (t.operation, t.downstream, t.error_spans) == ("POST /pay", "fraud-scorer", 2)
    assert rca(ctx).category == Category.DEPENDENCY
    assert "fails in fraud-scorer" in render_context(Alert(labels={"alertname": "x"}), Target(), ctx, [])


@respx.mock
def test_jaeger_error_spans():
    respx.get("http://jaeger.test/api/traces").mock(return_value=httpx.Response(200, json={"data": [{
        "processes": {"p1": {"serviceName": "checkout"}, "p2": {"serviceName": "inventory"}},
        "spans": [
            {"operationName": "GET /cart", "startTime": 1, "duration": 50000, "processID": "p1", "tags": []},
            {"operationName": "SELECT", "startTime": 2, "duration": 40000, "processID": "p2",
             "tags": [{"key": "error", "value": True}], "logs": [{"fields": [{"key": "message",
                                                                               "value": "deadlock detected"}]}]}]}]}))
    ctx = collect(TracingCollector(TracingConfig(enabled=True, kind="jaeger", url="http://jaeger.test")),
                  Alert(labels={"alertname": "X", "service": "checkout"}))
    assert ctx.traces[0].downstream == "inventory" and ctx.traces[0].sample == "deadlock detected"


@respx.mock
def test_remote_git_commits():
    respx.get("https://api.github.com/repos/acme/payment-api/commits").mock(return_value=httpx.Response(200, json=[
        {"sha": "0123456789abcdef", "commit": {"message": "Raise pool size\n\nbody",
                                               "committer": {"date": "2026-12-06T10:00:00Z"}}}]))
    col = RemoteGitCollector([GitRepo(repo="acme/payment-api", workloads=["payment-api"]),
                              GitRepo(repo="acme/other", workloads=["other"])])
    ctx = collect(col, Alert(labels={"alertname": "X", "namespace": "pay", "deployment": "payment-api"}))
    assert [c.description for c in ctx.changes] == ["acme/payment-api commit 0123456789: Raise pool size"]


def test_a_broken_source_is_reported_not_fatal():
    @respx.mock
    def run():
        respx.post("https://vc.test/api/session").mock(return_value=httpx.Response(503))
        return collect(VMwareCollector(VMwareConfig(url="https://vc.test")),
                       Alert(labels={"alertname": "X", "vm": "a"}))

    ctx = run()
    assert ctx.errors and ctx.errors[0].startswith("vmware")
