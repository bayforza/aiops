# HolmesGPT with AIOps Copilot

HolmesGPT (CNCF, Apache 2.0) is an agent: it gets a question, calls read-only tools (kubectl, Prometheus,
Loki, Elasticsearch, databases, ...) in a loop and writes an answer. AIOps Copilot is the decision layer around
it: grouping, rules, memory, the evidence score, runbooks, PRs, verification and audit. They work together like
this:

```
alert ─▶ grouping ─▶ rules + collectors ─▶ memory hit? ──yes──▶ answer (no model)
                                              │ no
                                              ▼
                                     local model (+ similar incidents)
                                              │ still uncertain?
                                              ▼
                                     HolmesGPT with the LOCAL model   ◀── deep investigation, its own tools
                                              │ still uncertain, cloud allowed, data not local-only?
                                              ▼
                                     HolmesGPT with CLAUDE (optional)
                                              │
                                              ▼
                     evidence score + policy gate + runbook ─▶ proposal / PR ─▶ 24 h verification ─▶ memory
```

- HolmesGPT is asked **only** when the cheaper steps stayed uncertain: below `investigation.escalate_below`
  and no strong rule. Most incidents never reach it, and known ones are answered from memory.
- Its answer comes back in our JSON schema and is held to the same evidence score as any model. It never
  overrides a definitive rule (OOMKilled, ImagePullBackOff, ...), never picks a fix outside the runbooks and
  never executes anything.
- **Local first, Claude optional.** HolmesGPT has a `modelList`. The copilot sends `"model": "local"` first.
  `"model": "claude"` is sent only when `investigation.holmesgpt.cloud_model` is set, `cloud.enabled` is true
  (and `environment.allow_cloud` on a live cluster), the incident is not in a local-only namespace or
  classification, and the local investigation stayed uncertain.
- **Data residency.** Inside its loop HolmesGPT sends tool results (logs, describe output) to its model as
  they are. That is fine for the local model. For Claude nothing can be anonymised inside the loop, so the
  copilot's local-only rules decide before the call, and the call is in the audit log.

## Install

Both run in the same namespace. The copilot chart's Ollama serves both.

```bash
# 1. The copilot (with Ollama)
helm upgrade --install aiops-copilot charts/aiops-copilot -n aiops --create-namespace -f my-values.yaml

# 2. HolmesGPT, using the same Ollama; read-only toolsets, no shell, no internet
helm repo add robusta https://robusta-charts.storage.googleapis.com && helm repo update
helm upgrade --install holmes robusta/holmes -n aiops -f charts/aiops-copilot/examples/holmes-values.yaml

# 3. HolmesGPT's API key into the copilot's secret
key=$(kubectl -n aiops get secret holmes-holmes-api-auth -o jsonpath='{.data.apiKey}' | base64 -d)
kubectl -n aiops create secret generic aiops-copilot-env --from-literal=AIOPS_HOLMES_API_KEY="$key" \
  --dry-run=client -o yaml | kubectl apply -f -
```

Then in the copilot's values (`config:`):

```yaml
investigation:
  escalation: holmesgpt
  escalate_below: 0.6
  holmesgpt:
    url: http://holmes-holmes.aiops.svc:80
    model: local            # the name in HolmesGPT's modelList
    cloud_model: null       # "claude" to allow Claude as the last step
secrets:
  existingSecret: aiops-copilot-env
```

### Adding Claude (optional)

1. In `holmes-values.yaml` uncomment the `claude` entry of `modelList` and create the key secret:
   `kubectl -n aiops create secret generic holmes-llm-keys --from-literal=ANTHROPIC_API_KEY=...`, then set
   `extraEnvVarsSecrets: [holmes-llm-keys]`.
2. In the copilot: `investigation.holmesgpt.cloud_model: claude`, `cloud.enabled: true`, and on a live cluster
   `environment.allow_cloud: true`. Add sensitive namespaces to `cloud.local_only_namespaces`.

## Check it

- `kubectl -n aiops port-forward svc/holmes-holmes 5050:80` and `curl localhost:5050/healthz`.
- An incident that went to HolmesGPT shows a "deep investigation" block on its page, the model calls
  (`holmesgpt/local`, `holmesgpt/claude`) with time and tokens, and `escalation_called` in the timeline.
- `make eval` with `investigation.escalation: holmesgpt` compares rules, rules + local model and
  rules + local + HolmesGPT on the recorded incidents.
