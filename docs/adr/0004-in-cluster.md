# ADR 0004: Run the copilot inside the live cluster, on the monitoring nodes

- **Status:** Accepted, 2026-11-30
- **Decider:** Bayram Karagöz

## Context

ADR 0002 runs the copilot on a Windows workstation and kept "run it inside the cluster" for the
packaging phase (E5). The first live run on dc01-ops-rke2-vmw worked from the workstation, but a
workstation process stops when the PC sleeps, needs a token renewed every 24 hours and is not where a
platform team expects a monitoring component to live. The cluster has dedicated monitoring nodes
(mon-01/02/03: label `workload=monitoring`, taint `dedicated=monitoring:NoSchedule`).

The Thanos instance behind `the shared Thanos` holds several clusters, so un-filtered queries can
mix another cluster's series into the evidence.

## Decision

1. **A container image and plain manifests** (`Dockerfile`, `deploy/incluster/`, kustomize). A Helm
   chart stays in E5; manifests are enough for one cluster and easy to review.
2. **Same read-only identity.** The pod runs as ServiceAccount `aiops-copilot-ro` from
   `deploy/ops/rbac-readonly.yaml`. `kubernetes.in_cluster: true` loads the pod's credentials and nothing
   else; there is no silent fallback between in-cluster and kubeconfig credentials in either direction.
   A live environment must still pin `kubernetes.context` unless `in_cluster` is set.
3. **Pinned to the monitoring nodes** with `nodeSelector: workload=monitoring` and a toleration for the
   `dedicated=monitoring` taint. One replica (SQLite store, single writer), `Recreate` strategy,
   ReadWriteOnce PVC for the database, audit log and proposals.
4. **Locked-down pod:** non-root, read-only root filesystem, no privilege escalation, all capabilities
   dropped, RuntimeDefault seccomp. ClusterIP service; ingress traffic only from the namespace and
   port-forward. An Ingress manifest is provided but not enabled: the UI has no login yet.
5. **Pull, not push, still.** `alert_source.mode: poll` against the Alertmanager API; the cluster's
   Alertmanager configuration is unchanged.
6. **`prometheus.labels`** adds label matchers (e.g. `cluster="dc01-ops-rke2-vmw"`) to every query,
   including the doctor check.

## Consequences

- (+) Runs continuously, survives workstation restarts, no token renewal.
- (+) Same guardrails and identity as the workstation run; the workstation remains the dev loop.
- (-) An image has to be built and pushed to an internal registry; the cluster must be able to pull it.
- (-) The UI is reached with `kubectl port-forward` until authentication exists for the ingress.
- (-) No model in the pod yet: rules only, until a local model service is deployed (E5).
