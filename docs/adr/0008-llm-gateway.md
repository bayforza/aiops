# ADR 0008: An LLM gateway (Agentgateway) in front of every model, on by default

- **Status:** Accepted, 2026-12-11
- **Decider:** Bayram Karagöz

## Context

The copilot talks to several models: one or more local servers (Ollama, vLLM, llama.cpp), an embedding model,
an optional anonymised cloud second opinion, and HolmesGPT brings its own model calls. Each had its own URL
in the config, so adding or moving a model meant changing the copilot's config, usage numbers came only from
the copilot's own calls, and there was no single place for rate limits, guardrails or key handling. Cloud API
keys had to be given to the copilot pod.

## Decision

1. **One OpenAI-compatible gateway in front of every model.** The Helm chart runs
   [Agentgateway](https://agentgateway.dev) (open source, Linux Foundation, Rust; image
   `cr.agentgateway.dev/agentgateway`, pinned to v1.8.1) and points `llm.base_url`, `local_llms[].base_url`
   and the embedding `base_url` at it when they are left empty. The request's model name selects the backend
   (agentgateway's `llm.models`); the chart adds the bundled Ollama models itself, `gateway.models` adds others.
2. **On by default** (`gateway.enabled: true`). `false` restores direct calls to Ollama. Outside Kubernetes,
   `compose.yaml` runs the same gateway in front of the host's Ollama.
3. **The cloud model can go through it too** (`gateway.cloud.enabled`). Anonymisation and the local-only
   rules stay in the copilot, before the gateway; the gateway only holds the key, so `cloud.api_key_env` may
   now be `null` (no key needed from the copilot).
4. **Metrics from the gateway.** Agentgateway exports OpenTelemetry GenAI metrics on `:15020/metrics`
   (`agentgateway_gen_ai_client_token_usage`, `..._server_request_duration`, `..._client_cost_usd_total`).
   The chart annotates the pod for Prometheus and can create a ServiceMonitor. The copilot reads the same
   endpoint (`gateway.metrics_url`) and shows per-model requests, errors, latency, tokens and cost on the
   Models page (`GET /api/gateway`); this counts all traffic through the gateway, not only the copilot's.

## Consequences

- One more pod (small: 50m CPU / 64Mi requested). A gateway outage stops model calls; the copilot already
  falls back to rules when every model fails, so incidents are still analysed.
- The copilot's own per-call records (`model_calls`, accuracy by model) stay; the gateway view adds totals.
- The gateway config is generated from values and validated against the agentgateway 1.8 schema in review;
  site policies (rate limits, guardrails, auth) go in `gateway.extraConfig`.
- Anthropic as the cloud provider still uses the official SDK directly (server-side fallbacks); routing it
  through the gateway's `/v1/messages` is possible later.
