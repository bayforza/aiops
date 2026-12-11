# Installing with Helm

Everything runs in the cluster: the copilot, the local model (Ollama) and, optionally, PostgreSQL with pgvector
and HolmesGPT. The same chart is used in the Mac lab and on live clusters.

```bash
docker build -t registry.example.local/aiops/aiops-copilot:0.3.0 . && docker push ...
helm upgrade --install aiops-copilot charts/aiops-copilot -n aiops --create-namespace -f my-values.yaml
```

Start from `charts/aiops-copilot/examples/production-values.yaml` (live, Active Directory, pgvector,
Elasticsearch, Tempo, vCenter, a database, HolmesGPT) or `lab-values.yaml` (kind). `config:` is the copilot's
`config.yaml`; see `config.example.yaml` for every setting.

## Mac lab (kind)

```bash
make up                  # kind + Prometheus/Alertmanager/Grafana/Loki + the copilot chart (with Ollama)
make lab-ui              # http://localhost:8080/ui/, user admin, password LAB_ADMIN_PASSWORD (Makefile)
make scenario-oom        # faults as before; Alertmanager posts to the in-cluster service
```

Give Docker Desktop about 10 GB of memory. The 3B model runs on CPU inside kind; the first analysis waits
for the model download (`kubectl -n aiops logs -f job/aiops-copilot-ollama-pull-1`).

## Login

- **Local users:** `aiops-copilot hash-password` (or `kubectl exec deploy/aiops-copilot -- aiops-copilot
  hash-password`) prints a hash for `config.auth.users[].password_hash`.
- **LDAP / Active Directory:** `config.auth.ldap` with a service account (`bind_dn`, password in
  `AIOPS_LDAP_BIND_PASSWORD`), `user_filter: (sAMAccountName={username})` and `group_roles` mapping AD groups
  to `viewer` (read), `operator` (rate, acknowledge, resolve, mark a fix applied) or `admin`. Use `ldaps://`
  and `ca_file` for the domain CA.
- **Session key:** `AIOPS_SESSION_SECRET` in the secret (a long random string); without it sessions end when
  the pod restarts.
- **Alertmanager:** set `config.auth.webhook_token_env: AIOPS_WEBHOOK_TOKEN`, put the token in the secret and
  in Alertmanager's receiver (`http_config.authorization.credentials`).

## What the chart creates

| Object | Why |
|---|---|
| Deployment, Service, ConfigMap, PVC | The copilot; SQLite, audit log and proposals on the volume |
| ServiceAccount + ClusterRole (get/list/watch) | Read-only cluster access; `aiops-copilot doctor` proves it |
| NetworkPolicy | Only its namespace and the listed namespaces (Alertmanager, ingress) reach it |
| Agentgateway Deployment, Service, ConfigMap (default on) | LLM gateway in front of every model; see below |
| Ollama Deployment, Service, PVC, pull Job | Local model inside the cluster; `ollama.gpu.enabled` adds `nvidia.com/gpu` |
| PostgreSQL StatefulSet + Secret (optional) | pgvector knowledge base; password generated once and kept |
| Ingress (optional) | Refused unless `config.auth.enabled` |
| init container (optional) | Clones the GitOps repository so proposals render as diffs or PRs |

## LLM gateway (Agentgateway)

`gateway.enabled` (default `true`) runs [Agentgateway](https://agentgateway.dev) as one OpenAI-compatible
endpoint in front of every model ([ADR 0008](adr/0008-llm-gateway.md)). The copilot's `llm.base_url`,
`local_llms[].base_url` and the embedding `base_url` point at it when left empty, and the model name in the
request picks the backend:

- every `ollama.models` entry and `ollama.embeddingModel` is added automatically under its own name;
- more local servers (vLLM, llama.cpp, a second Ollama) go in `gateway.models`;
- `gateway.cloud.enabled` routes the cloud second opinion through it too (set `config.cloud.enabled: true`
  as well). The copilot still anonymises the summary first, and only the gateway pod gets the cloud key.

```yaml
gateway:
  models:
    - {name: qwen3-30b-a3b, provider: openAI, baseUrl: "http://vllm.llm.svc:8000/v1", model: Qwen/Qwen3-30B-A3B}
config:
  local_llms:
    - {name: qwen3-30b, model: qwen3-30b-a3b}   # base_url filled in: the gateway
```

Token usage, latency, errors and (with a cost catalog) cost per model are on `:15020/metrics`
(`agentgateway_gen_ai_*`). The pod has `prometheus.io/*` annotations; with the Prometheus Operator set
`gateway.metrics.serviceMonitor.enabled: true`. The UI's **Models** page shows the same numbers per model.
Policies, rate limits and guardrails can be added with `gateway.extraConfig`, which is merged into the
generated config. `gateway.enabled: false` goes back to calling Ollama directly.

Outside Kubernetes, `compose.yaml` runs the same gateway (`docker compose up -d`).

