# AIOps Copilot: Community Edition

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**New here?** Watch the animated walkthrough: [AIOps Copilot Academy](https://bayforza.github.io/aiops/)
(live topology with inputs, collectors, the six analysis steps, actions and notifications, and every pipeline stage; source in [`site/`](site/)).

A **read-only** incident copilot that runs inside your organisation, installed with one Helm chart into any
Kubernetes cluster. It groups the alerts of one problem into one incident, gathers context from every layer
(Kubernetes, Prometheus, Loki / Elasticsearch / OpenSearch / Graylog, Tempo / Jaeger, VMware, Nutanix,
databases, the network, Git), finds the root cause with rules and a **local LLM**, and proposes the fix as a
**pull request** or runbook. Its own cluster access is read-only and it never merges. If you allow it, an
approved fix can run as an **action through your delivery system** (Argo CD, Flux, AWX, a CI pipeline), never
with `kubectl` by the copilot. Every step can be announced in Slack, Teams, e-mail or your on-call tool.

After a fix is applied it **watches for 24 hours**. If the problem stays gone, it learns the root cause and fix,
and the next time the same problem appears it answers **from memory, without asking any model**. The cloud is
asked rarely, only with anonymised data, and only if you allow it; the local model is asked less and less.

```
Alert inputs ─▶ grouping (one problem = one incident, storms folded)
                   │
                   ▼
          collectors (read-only) ─▶ rules + Drain3 ─▶ memory hit? ──yes──▶ verified root cause + fix (no model)
                                                         │ no
                                                         ▼
                                    local LLM + similar verified incidents (RAG, pgvector)
                                                         │ uncertain?
                                                         ▼
                              cloud second opinion (anonymised, optional) · HolmesGPT deep investigation
                                                         │
                                                         ▼
               evidence score + policy gate ─▶ runbook ─▶ GitOps PR / manual steps (a human approves)
                                                         │      or approved action (Argo CD / Flux / AWX / CI)
                                                         │
                                                         ▼
                         fix applied ─▶ 24 h verification ─▶ worked / failed ─▶ memory + LoRA training data
```

![Overview page (kind lab)](docs/images/ui-overview.png)

## Incident UI

`make run` serves the UI at `http://localhost:8080/ui/` (no build step, no external requests, works air-gapped).

The menu on the left has three groups. Pages open with a short summary; the details are one click away.
The UI is in English or Turkish (the EN/TR switch in the top bar, or the browser language); translations live
in `src/aiops_copilot/ui/i18n.js`.

- **Overview:** a one-screen report: open incidents, actions waiting for approval, verified fixes, root cause
  accuracy, time to analysis, the incidents that need attention, incidents per day, the top root causes and
  the health of every integration. **Reports** has the detailed numbers: accuracy per model and category,
  latency per stage, confidence calibration, local or cloud.
- **Incidents** and **Alerts:** filter and search; the Alerts page filters by input.
- **Incident detail:** the root cause with its main evidence, the fix (runbook steps, PR link, proposed diff),
  the action plan with *Approve and run*, verification and rating. Signals, log patterns, metrics, changes,
  the cloud second opinion, the deep investigation, the response-time waterfall, model calls, alert labels,
  grouped alerts and the audit timeline sit in collapsed sections below.
- **Rating:** operators mark the root cause and the fix as correct, partly correct or wrong and can write what
  the real cause was. Accuracy per model is computed from these ratings.
- **Models** and **Knowledge:** the configured local and cloud models with their success rate, latency and
  tokens; the fixes the copilot learned.
- **Inputs, Collectors, Actions, Notifications:** what is configured in the Helm values (`config.inputs`,
  `config.collectors`, `config.actions` with `config.policy`, `config.notifications`), read-only, with counters,
  recent errors, which runbooks use each action, and *Send test* for channels. Secrets are never shown: only
  the environment variable names, marked when the pod has them.

Try it without a cluster: `make demo-ui` runs the recorded incidents into `out/aiops.db`, then `make run`.

![Incident detail with the action plan (kind lab)](docs/images/ui-incident.png)

## Install

```bash
helm upgrade --install aiops-copilot charts/aiops-copilot -n aiops --create-namespace -f my-values.yaml
```

The chart brings the copilot (read-only ClusterRole, NetworkPolicy, non-root), Ollama with the model pulled
for you (GPU optional), [Agentgateway](https://agentgateway.dev) as the LLM gateway in front of every local and
cloud model (per-model usage and metrics, [ADR 0008](docs/adr/0008-llm-gateway.md)), and optionally PostgreSQL
with pgvector. Login with local users or LDAP / Active
Directory groups. Guide: [docs/helm.md](docs/helm.md). HolmesGPT next to it: [docs/holmesgpt.md](docs/holmesgpt.md). k8sgpt's analyzers as extra signals: [docs/k8sgpt.md](docs/k8sgpt.md).
All sources and their least-privilege accounts: [docs/sources.md](docs/sources.md). Alert inputs (Alertmanager,
Grafana, PagerDuty, Opsgenie, Datadog, Dynatrace, Splunk, Zabbix, Elastic, OpenSearch, Azure, AWS, GCP, e-mail,
generic JSON): [docs/inputs.md](docs/inputs.md). Notifications (Slack, Teams, e-mail, Grafana IRM, PagerDuty,
Opsgenie / JSM, Jira, ServiceNow, any webhook) by event and filter: [docs/notifications.md](docs/notifications.md). More sources
(Argo CD / Flux history, Splunk, Datadog, Dynatrace, GitHub Actions, GitLab CI, Jenkins, Azure DevOps):
[docs/collectors.md](docs/collectors.md).

## What makes it different

- **Alert grouping first.** Alerts with the same workload, VM, host or service, or on the same node or datastore,
  within 15 minutes join one incident; more than 10 new problems at once become one storm incident. One
  analysis, one notification. The UI shows the noise removed.
- **Learns from outcomes, not from its own confidence.** "Fix applied" (or the PR merged) starts a 24-hour
  window. The problem coming back, or the alert still firing at the end, is a failure. After two verified
  successes the same problem is answered from memory in milliseconds; a later failure sends it back to the models.
- **Local first.** Rules and memory before the local model, the local model before HolmesGPT, the cloud last and
  never for local-only namespaces or classified data.
- **Every layer.** Infrastructure, database and network categories with their own rules and runbooks.
- **Plugs into the tools you have.** Alerts from 15 tools, collectors for GitOps, CI and log platforms, actions
  through Argo CD, Flux, AWX or CI, notifications to chat and on-call. All of it is set in the Helm values and
  shown read-only in the UI (English or Turkish), with health and recent errors per integration.

## Design principles

- **Rules first, then the model.** Definitive signals such as OOMKilled, ImagePullBackOff and
  CreateContainerConfigError are found by rules. The model summarises them and reads from the logs what
  the rules miss (e.g. a YAML error, a DNS failure). If the model contradicts a definitive rule,
  confidence is lowered and no PR is opened.
- **Small context.** 500 log lines collapse to 5-20 templates with Drain3; the prompt is ~1,500 tokens.
  This is what makes CPU-only inference practical.
- **The model does not invent fixes.** It only picks one of the approved runbooks under `runbooks/`;
  the patch itself is produced by code (`increase_memory_limit`, `rollback_image`).
- **Graded autonomy.** `autonomy_level: 0` only notifies and writes a diff preview. `1` opens a PR when
  the confidence threshold is met. `2` turns the runbook's actions (Argo CD sync, Flux reconcile, AWX job,
  GitHub / GitLab / Jenkins / Azure DevOps pipeline, webhook) into a plan an operator approves in the UI.
  `3` runs allow-listed runbook + action pairs without waiting. Changes always go through those systems,
  never `kubectl apply` or `exec` by the copilot: [docs/actions.md](docs/actions.md).
- **Auditability.** Every step is written, hash-chained, to `out/audit.jsonl`; check its integrity with
  `aiops-copilot audit-verify`.

## Several models, local first, cloud only when needed

`llm` plus `local_llms` list the local models in the order they are tried: when one fails or times out the
next one answers, and the UI records which one did. The cloud second opinion (`cloud.provider: openai` for any
OpenAI-compatible endpoint, or `anthropic` for Claude through the official SDK) is a separate step below.


The model's self-reported confidence is not trusted on its own. `confidence.py` computes a separate
**evidence score** from what was actually observed: is there a definitive signal for the category, do
independent sources (Kubernetes, metrics, logs) point at the same cause, do the rules and the model agree.

`routing.py` decides whether a second opinion is allowed and needed (in this order):

| Condition | Route |
|---|---|
| `cloud.enabled: false` (default) | local |
| namespace is in `local_only_namespaces` | local only |
| alert has `data_classification=restricted/confidential` | local only |
| API key env var not set | local |
| `min(confidence, evidence score) >= min_local_confidence` | local |
| otherwise | cloud, with an anonymised summary |

Text sent to the cloud goes through `anonymize.py`: secrets are removed, names and addresses are replaced
with placeholders such as `WORKLOAD_1` and `HOST_1`, and the answer is shown to the operator with the
real names. If the cloud answer is not better supported by the evidence, the local result is kept; even
when it is adopted, its confidence cannot exceed its evidence score, so no PR is opened on the cloud's
word alone. The full text that was sent is kept in the audit log and in `second_opinion.sent_payload`.
Details: [SECURITY.md](SECURITY.md).

```bash
export AIOPS_CLOUD_API_KEY=...        # the key lives in the environment, not in the config file
AIOPS_CLOUD_ENABLED=true .venv/bin/python -m eval.run_eval --cloud   # cloud_route_rate, cloud_agreed
```

### Making the local model better over time

Operator ratings close the loop: confirmed incidents become the knowledge base for RAG and few-shot
examples, and later the training data for a LoRA adapter, so the cloud is asked less and less. The methods,
cheapest first, and how to run each one: [docs/local-first.md](docs/local-first.md)
([ADR 0003](docs/adr/0003-local-first-learning-loop.md)).

```bash
make train-data   # operator-confirmed incidents -> out/<env>/training/train.jsonl (chat format, stays local)
```

## Local test environment (macOS on Apple Silicon, 16 GB)

Everything runs inside the kind cluster, installed with the same Helm chart as production: nothing but
Docker Desktop, kind, kubectl and helm on the Mac. Give Docker Desktop about 10 GB of RAM.

```bash
make setup          # kind, kubectl, helm (Ollama and .venv only for development with make run)
make up             # kind + Prometheus/Alertmanager/Grafana + Loki + Alloy + the copilot chart with Ollama
make lab-ui         # UI on http://localhost:8080/ui/ (user admin, password LAB_ADMIN_PASSWORD in the Makefile)

make scenario-oom           # checkout-api OOMKilled           → proposes a memory limit increase
make scenario-bad-deploy    # payment-gateway crashes on a new image → proposes rollback to the previous image
make scenario-image-pull    # inventory-svc wrong image tag     → proposes rollback
make scenario-config-error  # notification-svc missing ConfigMap → manual recommendation
make scenario-reset
```

To try an approved action end to end: `make lab-argocd` installs Argo CD and the payment-gateway Application,
then upgrade the chart with `examples/lab-actions-values.yaml` and an Argo CD token (the commands are at the top
of that file). After `make scenario-bad-deploy` the incident's action plan shows the `argocd-sync` step waiting
for approval; *Approve and run* rolls back through Argo CD. See [docs/actions.md](docs/actions.md).

The alert arrives within 1-2 minutes. Results:

- `out/incidents/<id>.json`: the full analysis (signals, evidence, root cause, timings)
- `out/<id>.patch` and `out/<id>-pr.md`: the proposed diff and PR text (dry run)
- `http://localhost:8080/incidents`: API
- Grafana `http://localhost:3000` (admin/admin, local test cluster only), Prometheus `:9090`, Alertmanager `:9093`

**To open real PRs:** set `gitops.dry_run: false` in `environments/mac.yaml` and `export GITHUB_TOKEN=...`
(a fine-grained token with `contents:write` + `pull_requests:write` on this repository only).
The copilot uses a temporary git worktree and never touches your working directory. The scenario scripts
make their "deploy" inside `gitops/apps`, so in PR mode commit and push that change first.

> Alertmanager reaches the copilot through the in-cluster service `aiops-copilot.aiops.svc:8080`. If it does
> not, check `kubectl -n monitoring logs alertmanager-kps-kube-prometheus-stack-alertmanager-0`.
> `make run` still runs the copilot from the source tree for development.

## Two environments: Mac lab and a live cluster

The same code runs in the kind lab above and, read-only, against a real cluster from a Windows
workstation (`dc01-ops-rke2-vmw`, RKE2 with Rancher Monitoring). One config file per environment
(`environments/`), live guardrails enforced in code, alerts pulled from Alertmanager instead of a
webhook, a read-only ServiceAccount verified by `aiops-copilot doctor`, and a red LIVE badge in the UI.

```powershell
.\scripts\ops\ops.ps1 setup; .\scripts\ops\ops.ps1 rbac; .\scripts\ops\ops.ps1 kubeconfig
.\scripts\ops\ops.ps1 connect; .\scripts\ops\ops.ps1 doctor; .\scripts\ops\ops.ps1 run
```

Guide: [docs/environments.md](docs/environments.md). Decision: [ADR 0002](docs/adr/0002-two-environments.md).

## Model evaluation (eval)

`eval/fixtures.yaml` contains 12 recorded incidents:

```bash
make eval-rules     # rules only: 10/12 (2 cases are deliberately unsolvable by rules)
make eval           # rules + local model: accuracy and time per case
```

Results are written to `out/eval/results-<model>.json`. Compare different models
(`AIOPS_LLM_MODEL=...`) and a CPU-only llama.cpp server on the same table. Adding fixtures from your own
past incidents is the most convincing part of a proof of concept.

## Development

```bash
make test           # pytest (LLM, cloud and GitHub are mocked; no cluster needed)
make lint
.venv/bin/aiops-copilot -c config.yaml analyze alert.json   # analyse a single alert
```

The model writes `root_cause` in the language set by `llm.language` (default `en`).

## Layout

| Path | Contents |
|---|---|
| `src/aiops_copilot/collectors/` | Kubernetes, Prometheus, Loki, Elasticsearch/OpenSearch/Graylog, Tempo/Jaeger, VMware, Nutanix, databases, network, Git (read-only) |
| `src/aiops_copilot/correlate.py` | Alert grouping and storm detection |
| `src/aiops_copilot/knowledge.py`, `vectors.py` | Learned resolutions, RAG, sqlite / pgvector, embeddings |
| `src/aiops_copilot/verify.py` | 24 h post-action verification |
| `src/aiops_copilot/auth.py` | Login: local users, LDAP / Active Directory, sessions |
| `charts/aiops-copilot/` | Helm chart; `examples/` for the lab, production and HolmesGPT |
| `scripts/train/` | LoRA training (mlx-lm, Unsloth) and the eval gate |
| `src/aiops_copilot/preprocess/` | Drain3 log summary, rule-based signals, context budget |
| `src/aiops_copilot/providers/` | Pluggable engines: signal providers (rules, k8sgpt) and deep investigators (next HolmesGPT) |
| `src/aiops_copilot/llm.py` | Model clients, prompt and answer JSON schema |
| `src/aiops_copilot/pipeline.py` | Flow, model + rule merge, policy gate |
| `src/aiops_copilot/confidence.py` | Evidence-based confidence score |
| `src/aiops_copilot/routing.py` | Local / cloud routing decision |
| `src/aiops_copilot/anonymize.py` | Secret removal, reversible masking |
| `src/aiops_copilot/actions/` | GitOps patches and opening PRs |
| `src/aiops_copilot/store.py` | SQLite store: incidents, received alerts, operator ratings |
| `src/aiops_copilot/stats.py` | Accuracy, model usage and latency numbers for the UI |
| `src/aiops_copilot/ui/` | The incident UI (plain HTML/CSS/JS); `i18n.js` holds the Turkish translations |
| `src/aiops_copilot/integrations.py` | Read-only views of inputs, collectors, actions and channels for the UI (no secrets) |
| `site/` | The Academy: animated walkthrough, published to GitHub Pages |
| `runbooks/` | Approved fixes (the model only picks from these) |
| `gitops/apps/` | Demo applications and failure scenarios |
| `environments/` | `base.yaml` + one file per environment (`mac.yaml` lab, `ops.example.yaml` live) |
| `src/aiops_copilot/inputs/` | Alert inputs: webhook adapters per tool, pollers, e-mail, generic mapping |
| `src/aiops_copilot/collectors/external.py` | The `collectors:` list: GitOps history, Splunk / Datadog / Dynatrace, CI/CD runs |
| `src/aiops_copilot/actions/runner.py` | Approved actions: planning from runbooks, one adapter per delivery system |
| `src/aiops_copilot/notify/` | Notifications: events, message rendering, one channel class per tool |
| `src/aiops_copilot/doctor.py` | Environment preflight, read-only proof via SelfSubjectAccessReview |
| `deploy/` | kind and monitoring stack values; `deploy/ops/` read-only RBAC for a live cluster |
| `scripts/ops/ops.ps1` | Windows: RBAC, read-only kubeconfig, port-forwards, doctor, run |
| `eval/` | Recorded incidents and accuracy/latency measurement |

## Roadmap

| Week | Scope | Status |
|---|---|---|
| 1 | Local AI engine: collectors, Drain3, rules, local LLM, runbooks, dry-run PR, audit, eval | Done |
| 2 | Hybrid AI: evidence score, local/cloud routing, anonymisation, cloud usage rate | Done |
| 3 | Feedback and knowledge base: incident UI, correct/partial/wrong rating, accuracy and latency per model, several local models, Claude as cloud option | Done |
| 3b | PostgreSQL + pgvector, RAG over verified incidents, answers from memory, 24 h fix verification, alert grouping, LoRA scripts | This release |
| 3d | Helm chart (copilot + Ollama + pgvector), login with LDAP / Active Directory, VMware, Nutanix, databases, network, Elasticsearch/OpenSearch/Graylog, Tempo/Jaeger, GitHub/GitLab, HolmesGPT adapter | This release |
| 3e | Buttons in Slack and in Teams through a bot (rate, mark fix applied; signed callbacks), links in Teams webhook cards | This release |
| 3f | Integrations: alert inputs from 15 tools, notification channels (Slack, Teams, e-mail, Grafana IRM, PagerDuty, Opsgenie, webhook), approved actions (Argo CD, Flux, AWX, GitHub/GitLab/Jenkins/Azure DevOps pipelines), collectors for Argo CD, Flux, CI, Splunk, Datadog, Dynatrace; Academy lessons for each | This release |
| 3g | Simpler UI: left menu, one-screen overview, Reports page, integration pages (inputs, collectors, actions, notifications), Turkish UI; Academy without scenarios | This release |
| 4 | Remediation: Jira and ServiceNow tickets (open, update, close per incident), Terraform plan and apply as two approved pipeline steps (docs/actions.md) | This release |
| E1-E6 | Engines: k8sgpt as a signal provider, HolmesGPT as deep investigation, behind our decision layer. See [ROADMAP.md](ROADMAP.md) | E1 done |
| 3c | Two environments: Mac lab + live cluster from Windows (poll mode, read-only SA, live guardrails, doctor) | Done |
| ★ | CI, signed images, 20+ scenarios including infrastructure and database cases, demo video | Planned |

## Contributing and license

Apache License 2.0. See [CONTRIBUTING.md](CONTRIBUTING.md) for contributions and [SECURITY.md](SECURITY.md)
for reporting vulnerabilities. Enterprise installation, integration and support are offered separately.
