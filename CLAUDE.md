# AIOps Copilot: notes for Claude Code sessions

Local, read-only incident copilot (RCA + GitOps PR proposals). Python 3.11+, FastAPI, tests with pytest.
Read `docs/environments.md` before running anything against a cluster.

## Which machine am I on?

| Host | Environment | Config | How to run |
|---|---|---|---|
| macOS (MacBook) | **lab**: kind cluster `kind-aiops` | `environments/mac.yaml` | `make run`, `make scenario-*`, `make eval` |
| Windows workstation | **live**: `dc01-ops-rke2-vmw` (RKE2 on vSphere) | `environments/ops.yaml` | `scripts\ops\ops.ps1 <cmd>` |
| Pod in `dc01-ops-rke2-vmw` | **live**, in-cluster on the monitoring nodes | `deploy/incluster/config.yaml` (git-ignored) | `kubectl apply -k deploy/incluster` (only when the user asks) |

Check with `uname` / `$env:OS` before choosing commands. On Windows use PowerShell, not `make`.

## Rules for the live cluster (dc01-ops-rke2-vmw)

- It is a real cluster with real monitoring. Observe only.
- Never run `scripts/scenario.sh` / `make scenario-*` against it (the script refuses non-kind contexts; do
  not work around that).
- Never `kubectl apply/delete/patch/scale/rollout/exec` with the admin context, except
  `ops.ps1 rbac` when the user asks for it. Read-only `kubectl get/describe/logs` is fine when the user
  asks for diagnosis.
- The copilot uses only `.secrets/dc01-ops-rke2-vmw-ro.kubeconfig`. Do not point `kubernetes.kubeconfig`
  at the admin kubeconfig to "make doctor pass".
- Do not set `gitops.dry_run: false`, `cloud.enabled: true`, `policy.autonomy_level` 2 or higher, `actions`
  or the `environment.allow_*` flags in `ops.yaml` unless the user explicitly asks in this session.
- Never commit `environments/ops.yaml`, `.secrets/`, kubeconfigs, tokens or `out/`.

## Everyday commands

```bash
make test        # or: .venv\Scripts\python -m pytest -q
make lint
make eval-rules  # rules-only baseline on recorded incidents (no cluster needed)
make doctor      # ENV=mac by default; on Windows: .\scripts\ops\ops.ps1 doctor
```

## Code conventions

- English in code, docs and user-facing messages. The web UI is also translated to Turkish: a new UI string needs
  an entry (or a pattern) in `src/aiops_copilot/ui/i18n.js`.
- File IO always with `encoding="utf-8"` (the code runs on Windows).
- New settings go in `config.py` with a comment, and in `environments/*.example.yaml` / `config.example.yaml`.
- The copilot's own cluster access is read-only. Remediation is a proposed patch or PR, or (autonomy level 2+,
  ADR 0007) an action run through a delivery system (Argo CD, Flux, AWX, CI) after approval; never
  `kubectl apply/exec` by the copilot.
- Design decisions get an ADR in `docs/adr/`.
