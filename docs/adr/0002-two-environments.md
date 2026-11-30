# ADR 0002: One codebase, two environments: a lab on the Mac and a live cluster from Windows

- **Status:** Accepted, 2026-11-30
- **Decider:** Bayram Karagöz

## Context

The copilot has been tested only on a kind cluster on the MacBook, where faults are produced on purpose
(`make scenario-*`). That proves the pipeline but not the product: real alerts are noisier, the
monitoring stack is someone else's (Rancher Monitoring on RKE2), logs may not be in Loki, and the
cluster cannot be broken for a demo.

A live cluster is now available: **dc01-ops-rke2-vmw**, an RKE2 cluster on vSphere with its own
Prometheus/Alertmanager, reachable from a Windows workstation (not from the Mac).

Both must be usable side by side, from the same repository, managed from Claude Code sessions on
each machine, without one environment's settings, data or habits leaking into the other.

## Decision

1. **One codebase, one config file per environment.** `environments/base.yaml` holds what is shared;
   `environments/mac.yaml` (lab, committed) and `environments/ops.yaml` (live, git-ignored, from
   `ops.example.yaml`) start with `extends: base.yaml` and override only what differs. Maps merge,
   lists replace. Each environment has its own `out/<env>/` (incident DB, audit log, patches).

2. **`environment.kind: live` turns on guardrails in code, not in documentation.** Config validation
   refuses a live environment that:
   - opens real PRs (`gitops.dry_run: false`) without `environment.allow_pull_requests: true`,
   - sends anything to a cloud model without `environment.allow_cloud: true`,
   - does not pin `kubernetes.context` (a `kubectl config use-context` on the workstation must never
     redirect the copilot to another cluster).
   The UI header shows a red **LIVE** badge with the environment name.

3. **Pull, do not push, on the live cluster.** `alert_source.mode: poll` reads active alerts from the
   Alertmanager v2 API every 30 s. Alertmanager cannot reach a workstation and its configuration is
   owned by the platform team; polling needs neither. New fingerprints are analysed once; alerts that
   disappear close their incident. Namespace and severity filters keep the first runs small.
   The lab keeps `mode: webhook`.

4. **Two identities on the workstation.** The operator's own kubectl context is used only to apply
   the RBAC once, mint a short-lived token and open port-forwards. The copilot itself uses a
   ServiceAccount (`aiops-copilot-ro`) with `get/list/watch` on workload objects only: no secrets,
   no configmaps, no exec, no port-forward, no writes. `aiops-copilot doctor` proves this from the
   copilot's side with `SelfSubjectAccessReview` and fails on a live environment if any write verb
   is allowed.

5. **Port-forward first, ingress optional.** `scripts/ops/ops.ps1 connect` forwards Rancher
   Monitoring's Prometheus and Alertmanager to `127.0.0.1:19090/19093` and restarts the forward when
   it drops. For ingress URLs, each HTTP source accepts `auth` (internal CA file, bearer token or basic
   auth from environment variables; TLS verification cannot be switched off).

6. **Scenarios are kind-only, enforced.** `scripts/scenario.sh` passes `--context kind-aiops` to every
   kubectl call and refuses any non-kind context.

7. **Windows is a first-class host.** All file IO is explicit UTF-8; `ops.ps1` replaces the Makefile on
   Windows. The UI binds to `127.0.0.1` on the live environment.

## Consequences

- The live environment exercises the product on real, uncurated alerts with no change to the cluster
  beyond one namespace, one ServiceAccount and one read-only ClusterRole.
- Operator ratings on live incidents (`out/ops/aiops.db`) become the first real evaluation data. They stay
  on the workstation; turning them into eval fixtures needs anonymisation first (week 3b).
- Without Loki on the live cluster, log evidence is missing and confidence will be lower than in the lab.
  An Elasticsearch/Graylog collector moves up the roadmap.
- The LLM on the live side is either off (rules only), Ollama on the workstation, or the Mac's Ollama
  over the LAN. Real incident context never goes to a cloud model unless both `cloud.enabled` and
  `environment.allow_cloud` are set.
- A token from `ops.ps1 kubeconfig` expires (24 h by default); `ops.ps1 status` shows when.

## Alternatives considered

- **Run the copilot inside dc01-ops-rke2-vmw** with an Alertmanager webhook. Closest to production, but
  it changes the platform team's Alertmanager config and deploys an unreviewed workload. Kept for the
  Helm chart phase (E5).
- **Branches per environment.** Configuration drift and merge pain for what is only a few settings.
- **One config with `if env == ...` sections.** Harder to read and easy to run the wrong half.
