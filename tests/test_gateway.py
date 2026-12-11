# ruff: noqa: E501
"""LLM gateway (Agentgateway, ADR 0008): metrics parsing, the /api/gateway view and key-less cloud config."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx
import yaml
from fastapi.testclient import TestClient

from aiops_copilot.config import CloudConfig, GatewayConfig, LLMConfig, Settings
from aiops_copilot.factory import build_cloud_client
from aiops_copilot.gateway import fetch_usage, parse_samples, usage
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.server import create_app
from aiops_copilot.store import Store

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts" / "aiops-copilot"
METRICS_URL = "http://gw.test:15020/metrics"

# Shaped like agentgateway 1.8 /metrics output: metric and label names from its source, classic histograms.
METRICS = """\
# HELP agentgateway_gen_ai_client_token_usage Number of tokens used per request.
# TYPE agentgateway_gen_ai_client_token_usage histogram
agentgateway_gen_ai_client_token_usage_bucket{gen_ai_token_type="input",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",gen_ai_response_model="qwen2.5:3b-instruct",le="+Inf"} 3
agentgateway_gen_ai_client_token_usage_sum{gen_ai_token_type="input",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",gen_ai_response_model="qwen2.5:3b-instruct"} 2100
agentgateway_gen_ai_client_token_usage_count{gen_ai_token_type="input",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",gen_ai_response_model="qwen2.5:3b-instruct"} 3
agentgateway_gen_ai_client_token_usage_sum{gen_ai_token_type="output",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",gen_ai_response_model="qwen2.5:3b-instruct"} 180
agentgateway_gen_ai_client_token_usage_sum{gen_ai_token_type="input",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="cloud",gen_ai_response_model="gpt-4.1-mini"} 650
agentgateway_gen_ai_client_token_usage_sum{gen_ai_token_type="output",gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="cloud",gen_ai_response_model="gpt-4.1-mini"} 90
# TYPE agentgateway_gen_ai_server_request_duration histogram
agentgateway_gen_ai_server_request_duration_sum{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct"} 6.0
agentgateway_gen_ai_server_request_duration_count{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct"} 3
agentgateway_gen_ai_server_request_duration_sum{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",error_type="_OTHER"} 30.0
agentgateway_gen_ai_server_request_duration_count{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="qwen2.5:3b-instruct",error_type="_OTHER"} 1
agentgateway_gen_ai_server_request_duration_sum{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="cloud"} 1.5
agentgateway_gen_ai_server_request_duration_count{gen_ai_operation_name="chat",gen_ai_system="openai",gen_ai_request_model="cloud"} 1
# TYPE agentgateway_gen_ai_client_cost_usd_total counter
agentgateway_gen_ai_client_cost_usd_total{gen_ai_system="openai",gen_ai_request_model="cloud"} 0.00041
agentgateway_requests_total{method="POST",status="200"} 5
# EOF
"""


def test_parse_samples_reads_labels_and_skips_comments():
    samples = parse_samples('# HELP x\nfoo{a="1",b="say \\"hi\\""} 2.5\nbar 3\nbroken line\n')
    assert samples == [("foo", {"a": "1", "b": 'say "hi"'}, 2.5), ("bar", {}, 3.0)]


def test_usage_per_model():
    rows = {r["model"]: r for r in usage(METRICS)}
    assert list(rows) == ["qwen2.5:3b-instruct", "cloud"]  # most requests first
    q = rows["qwen2.5:3b-instruct"]
    assert (q["requests"], q["errors"], q["error_rate"]) == (4, 1, 0.25)
    assert (q["input_tokens"], q["output_tokens"]) == (2100, 180)
    assert q["avg_latency_ms"] == 2000  # failed calls are left out of the latency
    assert q["providers"] == ["openai"] and q["cost_usd"] is None
    c = rows["cloud"]
    assert (c["requests"], c["input_tokens"], c["output_tokens"], c["cost_usd"]) == (1, 650, 90, 0.0004)


@respx.mock
def test_fetch_usage_reports_an_unreachable_gateway():
    cfg = GatewayConfig(enabled=True, url="http://gw.test:4000", metrics_url=METRICS_URL)
    respx.get(METRICS_URL).mock(return_value=httpx.Response(503))
    out = asyncio.run(fetch_usage(cfg))
    assert out["models"] == [] and "unreachable" in out["error"]
    assert asyncio.run(fetch_usage(GatewayConfig())) == {"enabled": False, "url": None, "models": []}


@respx.mock
def test_api_gateway_and_info(settings, runbooks, tmp_path):
    settings.gateway = GatewayConfig(enabled=True, url="http://gw.test:4000", metrics_url=METRICS_URL)
    respx.get(METRICS_URL).mock(return_value=httpx.Response(200, text=METRICS))
    app = create_app(Pipeline(settings, [], runbooks), store=Store(str(tmp_path / "s.db")))
    with TestClient(app) as client:
        assert client.get("/api/info").json()["gateway"] == {"enabled": True, "url": "http://gw.test:4000"}
        body = client.get("/api/gateway").json()
    assert body["enabled"] and [m["model"] for m in body["models"]] == ["qwen2.5:3b-instruct", "cloud"]


def test_cloud_through_the_gateway_needs_no_key_in_the_copilot(monkeypatch):
    monkeypatch.delenv("AIOPS_CLOUD_API_KEY", raising=False)
    cloud = CloudConfig(enabled=True, base_url="http://gw.test:4000/v1", model="cloud", api_key_env=None)
    client = build_cloud_client(cloud, LLMConfig())
    assert client is not None and client.base_url == "http://gw.test:4000/v1" and client.model == "cloud"
    # The default still needs the key.
    assert build_cloud_client(CloudConfig(enabled=True), LLMConfig()) is None


def test_settings_accept_the_chart_gateway_block():
    s = Settings.model_validate({"gateway": {"enabled": True, "url": "http://x:4000", "metrics_url": "http://x:15020/metrics"},
                                 "cloud": {"api_key_env": None}})
    assert s.gateway.enabled and s.cloud.api_key_env is None


# --- Helm chart (skipped when helm is not installed) ---------------------------------------------------

helm = shutil.which("helm")
needs_helm = pytest.mark.skipif(helm is None, reason="helm not installed")


def render(*args: str) -> list[dict]:
    out = subprocess.run([helm, "template", "t", str(CHART), "-n", "aiops", *args], check=True,
                         capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def copilot_config(docs: list[dict]) -> dict:
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "t-aiops-copilot-config")
    return yaml.safe_load(cm["data"]["config.yaml"])


@needs_helm
def test_chart_enables_the_gateway_by_default():
    docs = render()
    gw = "http://t-aiops-copilot-gateway.aiops.svc:4000"
    assert {"Deployment", "Service"} <= {d["kind"] for d in docs if d["metadata"]["name"] == "t-aiops-copilot-gateway"}
    cfg = copilot_config(docs)
    assert cfg["llm"]["base_url"] == f"{gw}/v1"
    assert cfg["gateway"] == {"enabled": True, "url": gw, "metrics_url": "http://t-aiops-copilot-gateway.aiops.svc:15020/metrics"}
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "t-aiops-copilot-gateway")
    gcfg = yaml.safe_load(cm["data"]["config.yaml"])
    assert gcfg["llm"]["models"] == [{"name": "qwen2.5:3b-instruct", "provider": "openAI", "params": {
        "model": "qwen2.5:3b-instruct", "baseUrl": "http://t-aiops-copilot-ollama.aiops.svc:11434/v1", "apiKey": "local"}}]
    assert gcfg["config"]["statsAddr"] == "0.0.0.0:15020"


@needs_helm
def test_chart_cloud_through_the_gateway_and_off_switch():
    docs = render("--set", "gateway.cloud.enabled=true", "--set", "config.cloud.enabled=true")
    cloud = copilot_config(docs)["cloud"]
    assert cloud["base_url"].endswith("-gateway.aiops.svc:4000/v1") and cloud["api_key_env"] is None
    dep = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "t-aiops-copilot-gateway")
    env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    assert [e["name"] for e in env] == ["AIOPS_CLOUD_API_KEY"]

    off = render("--set", "gateway.enabled=false")
    assert not any("gateway" in d["metadata"]["name"] for d in off)
    assert copilot_config(off)["llm"]["base_url"] == "http://t-aiops-copilot-ollama.aiops.svc:11434/v1"
