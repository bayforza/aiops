# Environments: the Mac lab and the live ops cluster

Same repository, same code, two config files. Why it is built this way: [ADR 0002](adr/0002-two-environments.md).

```
                  github.com/bayforza/aiops  (code, base.yaml, mac.yaml, ops.example.yaml)
                     ▲ push                         │ pull
                     │                              ▼
┌─ MacBook (lab) ──────────────────────┐   ┌─ Windows workstation (live) ─────────────────────────┐
│ environments/mac.yaml   kind: lab    │   │ environments/ops.yaml (git-ignored)   kind: live     │
│                                      │   │                                                      │
│ kind-aiops ── Alertmanager ─webhook─▶│   │ copilot ──poll 30s──▶ 127.0.0.1:19093 ─┐             │
│   Prometheus, Loki   ◀── copilot     │   │         ──query────▶ 127.0.0.1:19090 ─┤ port-forward │
│ Ollama (Metal)       ◀── copilot     │   │         ──read-only SA──────────────────┤ (your ctx)  │
│ make scenario-*  (faults on purpose) │   │ UI on 127.0.0.1:8080, red LIVE badge    │             │
│ out/mac/                             │   │ out/ops/                                ▼             │
└──────────────────────────────────────┘   │                  dc01-ops-rke2-vmw (RKE2, vSphere)   │
                                           │                  cattle-monitoring-system            │
                                           └──────────────────────────────────────────────────────┘
```

| | Mac lab | Live ops cluster |
|---|---|---|
| Config | `environments/mac.yaml` (committed) | `environments/ops.yaml` (git-ignored) |
| `environment.kind` | `lab` | `live` → guardrails enforced in code |
| Alerts | Alertmanager webhook → `:8080` | copilot polls Alertmanager API |
| Cluster identity | your kind context | ServiceAccount `aiops-copilot-ro`, read-only, 24 h token |
| Logs | Loki | none yet (Graylog/Elasticsearch on the roadmap) |
| Model | Ollama on the Mac | off, Ollama on the PC, or the Mac's Ollama over LAN |
| PRs | dry run (or real PRs to `bayforza/aiops`) | dry run only, unless `allow_pull_requests` |
| Cloud model | optional | refused unless `allow_cloud` |
| Fault scenarios | `make scenario-*` | refused (kind contexts only) |
| Run with | `make` | `scripts\ops\ops.ps1` |
| Data | `out/mac/` | `out/ops/` |

## Mac lab

```bash
make setup && make up        # once
make run                     # ENV=mac is the default -> environments/mac.yaml
make scenario-oom            # in another terminal
make doctor                  # what can the copilot reach?
```

## Live: dc01-ops-rke2-vmw from Windows

Needs: Python 3.11+ (`py`), git, kubectl with a working context for the cluster (`dc01-ops-rke2-vmw`).

```powershell
git clone https://github.com/bayforza/aiops; cd aiops
.\scripts\ops\ops.ps1 setup         # .venv + environments\ops.yaml from the example
notepad environments\ops.yaml       # namespaces to watch, gitops.repo_path, llm
.\scripts\ops\ops.ps1 rbac          # once, with your admin context: namespace + read-only SA
.\scripts\ops\ops.ps1 kubeconfig    # .secrets\dc01-ops-rke2-vmw-ro.kubeconfig, prints "can-i" checks
.\scripts\ops\ops.ps1 connect       # Prometheus -> :19090, Alertmanager -> :19093
.\scripts\ops\ops.ps1 doctor        # must end with "ready"
.\scripts\ops\ops.ps1 run           # UI: http://localhost:8080/ui/
```

Daily: `ops.ps1 status` (forwards alive? token expired?), `ops.ps1 kubeconfig` when the token expired,
`ops.ps1 disconnect` when done.

**Different names on the cluster?** Rancher Monitoring defaults are assumed
(`cattle-monitoring-system`, `rancher-monitoring-prometheus:9090`, `rancher-monitoring-alertmanager:9093`).
Find yours with `kubectl -n cattle-monitoring-system get svc` and pass them:

```powershell
.\scripts\ops\ops.ps1 connect -MonitoringNamespace monitoring -PrometheusService kps-prometheus `
  -AlertmanagerService kps-alertmanager
```

**Admin context goes through the Rancher proxy** (`https://rancher.../k8s/clusters/c-xxxxx`)? The proxy
does not accept ServiceAccount tokens. Use the RKE2 API (or Rancher's authorized cluster endpoint):
`ops.ps1 kubeconfig -ApiServer https://<rke2-vip>:6443 -CaFile C:\certs\rke2-ca.crt`.

**Ingress instead of port-forward:** set `prometheus.url` / `alert_source.alertmanager_url` to the
ingress URLs and add `auth: {ca_file: ..., token_env: ...}`. Secrets are read from environment
variables, never from the file.

### Going live step by step

1. **Watch one namespace.** `alert_source.namespaces: [one-team-namespace]`, `llm.enabled: false`.
   Rules only: does the copilot see the alerts, target the right pod, find the rollout?
2. **Rate every incident** in the UI (correct / partial / wrong). This is the first real-world accuracy
   number, per environment.
3. **Add a model.** Ollama on the PC (`qwen2.5:3b-instruct` on CPU) or the Mac's Ollama on the LAN
   (`OLLAMA_HOST=0.0.0.0 ollama serve` on the Mac, `llm.base_url: http://<mac-ip>:11434/v1`). Compare
   the rated accuracy before and after.
4. **Widen the namespaces** once the noise is understood. Expect alerts without a pod
   (node, etcd, certificate): these are the next rules and runbooks to write.

## What makes an environment "live"

`environment.kind: live` makes config loading fail when:

- `gitops.dry_run: false` and `environment.allow_pull_requests` is not `true`
- `cloud.enabled: true` and `environment.allow_cloud` is not `true`
- `kubernetes.enabled` and no `kubernetes.context` is pinned

`doctor` additionally fails when the cluster credentials can create/delete pods, exec, patch or update
deployments, or read secrets.

## Managing both from Claude Code

Open the repository in Claude Code on each machine. `CLAUDE.md` tells every session which environment
it is on and what it must not do (no scenarios on the live cluster, no admin context for the copilot,
`ops.yaml` and `.secrets/` never committed). Code changes are made and pushed from either machine; the
other side pulls. Environment files other than `base.yaml`, `mac.yaml` and the examples stay local.

## In-cluster on dc01-ops-rke2-vmw (monitoring nodes)

Why: [ADR 0003](adr/0003-in-cluster.md). The same read-only ServiceAccount, running as a pod on
mon-01/02/03 instead of the workstation.

```powershell
docker build -t <registry>/aiops/aiops-copilot:0.2.0 .
docker push <registry>/aiops/aiops-copilot:0.2.0
cp deploy/incluster/config.example.yaml deploy/incluster/config.yaml   # set URLs + cluster label (git-ignored)
# set images[0].newName/newTag in deploy/incluster/kustomization.yaml
kubectl --context dc01-ops-rke2-vmw apply -f deploy/ops/rbac-readonly.yaml   # once (already done by ops.ps1 rbac)
kubectl --context dc01-ops-rke2-vmw apply -k deploy/incluster
kubectl --context dc01-ops-rke2-vmw -n aiops-system rollout status deploy/aiops-copilot
kubectl --context dc01-ops-rke2-vmw -n aiops-system port-forward svc/aiops-copilot 8080:8080   # UI
```

- The pod lands only on nodes labelled `workload=monitoring` and tolerates `dedicated=monitoring:NoSchedule`.
- Data (incident DB, audit log, proposals) lives on the `aiops-copilot-data` PVC.
- `prometheus.labels` keeps other clusters' series out of the evidence when Thanos holds several clusters.
- `deploy/incluster/ingress.yaml` exists but is not enabled: the UI has no login yet.
- A private registry needs an `imagePullSecrets` entry on the Deployment (or on the ServiceAccount).
- Remove: `kubectl -n aiops-system delete -k deploy/incluster` (keeps the RBAC and the namespace).
