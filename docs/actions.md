# Actions

A pull request does not fix anything until something syncs or runs it. From autonomy level 2 the copilot can
also **run actions**: the runbook names the steps, an operator approves them in the UI, and the copilot asks
the organisation's delivery systems to do the change. It never runs `kubectl apply` or `exec` itself, so
every change also shows up in that system's own history (Argo CD, Flux, AWX, the CI server). Design:
[ADR 0007](adr/0007-integrations.md).

## Autonomy levels

| Level | What happens |
|---|---|
| 0 | Analyse and notify. A diff preview is written for GitOps patches. |
| 1 | As 0, and open a pull request when the confidence reaches `policy.min_confidence`. |
| 2 | As 1, and the runbook's `remediation.actions` become an **action plan** on the incident. Nothing runs until an operator approves it. |
| 3 | As 2, and steps listed in `policy.auto_approve` run right away; the others still wait. |

Below `policy.min_confidence` no plan is made at all. On a live environment level 2 needs
`environment.allow_actions: true` and level 3 also `environment.allow_auto_actions: true`; the config is
refused otherwise.

```yaml
policy:
  autonomy_level: 2
  min_confidence: 0.6
  auto_approve: []                 # level 3: ["bad-deploy-rollback:argocd-sync", "disk-full:*"]
  approver_role: operator          # or admin
  verify_after_actions: true       # start the verification window when every step succeeded
```

## Configure actions, then name them in runbooks

`actions` are the tools the copilot may call, with their credentials. Runbooks say which of them fix
which problem, in what order:

```yaml
actions:
  - name: argocd-sync
    kind: argocd_sync
    url: https://argocd.example.local
    token_env: AIOPS_ARGOCD_TOKEN
    params: {application: "{{ target.workload }}"}
```

```yaml
# runbooks/site.yaml, or the chart's extraRunbooks
- id: bad-deploy-rollback
  title: Crash after the latest deploy - roll back
  category: bad_deploy
  match: {signals: [recent_rollout, crash_loop, app_error], alerts: [KubePodCrashLooping]}
  remediation:
    kind: gitops_patch
    action: rollback_image          # the PR (level 1)
    actions:                        # then, at level 2+, these steps in order
      - {action: argocd-sync, params: {prune: false}}
      - {action: smoke-test}
```

A runbook with the same `id` in `extra_runbooks_dirs` replaces the shipped one, so you can add actions
without editing the image. In the Helm chart put the files in `extraRunbooks` (mounted at
`/etc/aiops-runbooks`). A step that names an action this installation does not configure is left out of the
plan.

`params` are filled from the incident: `{{ target.workload }}`, `{{ target.namespace }}`, `{{ target.host }}`,
`{{ labels.<label> }}`, `{{ analysis.category }}`, `{{ id }}` (the incident id) and anything under
`{{ incident.* }}`. A runbook step's params override the action's.

## Approval

The incident page shows an **Actions** card: each step, its filled parameters, its state and who decided.
**Approve and run** runs the waiting steps in order; a failing step stops the rest. **Reject** closes them.
Both take a note for the audit log and need `policy.approver_role` (operator by default). The API is
`POST /api/incidents/<id>/actions/approve` and `.../reject` with `{"steps": ["s1"], "note": "..."}`
(`steps` left out = all waiting steps).

The audit log records `actions_planned`, `action_approved` / `action_rejected` (who, note) and `action_run`
(result, link, approver) for every step. Notifications: `action.awaiting_approval` when a plan waits,
`action.succeeded` / `action.failed` after each run (docs/notifications.md). When every step succeeded the
verification window starts (`fix_applied` by the approvers, source `actions`), so the copilot learns whether
the action fixed the problem.

## Kinds

| Kind | Needs | params |
|---|---|---|
| `argocd_sync` | `url` (Argo CD server), `token_env` (project or account token allowed to `sync`) | `application`, `prune`, `dry_run`, `revision`, `app_namespace`, `ui_url` (for the link) |
| `flux_reconcile` | write access to Flux objects (below) | `kind` (Kustomization, HelmRelease, GitRepository, OCIRepository, HelmRepository), `name`, `namespace` |
| `ansible_job` | `url` (AWX / AAP controller), `token_env` (OAuth2 token with execute on the template) | `job_template` (id), `extra_vars`, `limit`, `inventory`, `job_tags`, `skip_tags`, `api_prefix` (`/api/controller/v2` on AAP 2.5+) |
| `github_workflow` | `token_env` (fine-grained token, Actions: write); `url` for GitHub Enterprise (`https://ghe/api/v3`) | `repo`, `workflow` (file name or id; needs `workflow_dispatch`), `ref`, `inputs` |
| `gitlab_pipeline` | `url`, `token_env` (pipeline trigger token) | `project` (id or path), `ref`, `variables` |
| `jenkins_job` | `url`, `auth.username` + `auth.password_env` (the user's API token) | `job` (`folder/job`), `parameters` |
| `azure_devops_pipeline` | `url` (`https://dev.azure.com/<org>`), `token_env` (PAT, Build: read & execute) | `project`, `pipeline_id`, `branch`, `variables`, `template_parameters` |
| `webhook` | `url`; optional `token_env` (bearer) or `auth` | `method` (POST), `body` (default: the other params) |

Each step succeeds when the tool accepts the request (sync requested, job launched, pipeline queued) and
links to the run. Whether the change fixed the problem is what verification answers.

### Flux

`flux_reconcile` only sets the `reconcile.fluxcd.io/requestedAt` annotation, like `flux reconcile`. The
chart's role is off by default; turn it on for the namespaces that hold your Flux objects:

```yaml
actionsRBAC:
  flux:
    enabled: true
    namespaces: [flux-system]
```

That grants `get` and `patch` on Flux objects there and nothing else; the rest of the copilot stays
read-only. Outside the cluster, give the action its own `kubeconfig` (and `context`) with that role.

### Terraform: plan, approve, apply

Infrastructure fixes (a full datastore, a node pool that is too small) go through the Terraform pipeline you
already have, in two runbook steps. Each step waits for approval on its own, so the plan is reviewed before
anything is applied:

```yaml
actions:
  - name: tf-plan
    kind: github_workflow             # or gitlab_pipeline, jenkins_job, azure_devops_pipeline
    token_env: AIOPS_GITHUB_ACTIONS_TOKEN
    params: {repo: acme/infra, workflow: terraform.yml, ref: main,
             inputs: {command: plan, stack: "{{ labels.cluster }}", incident: "{{ id }}"}}
  - name: tf-apply
    kind: github_workflow
    token_env: AIOPS_GITHUB_ACTIONS_TOKEN
    params: {repo: acme/infra, workflow: terraform.yml, ref: main,
             inputs: {command: apply, stack: "{{ labels.cluster }}", incident: "{{ id }}"}}
```

```yaml
- id: datastore-full
  title: Datastore or storage container almost full
  category: disk_full
  match: {alerts: [VMwareDatastoreFull, NutanixStorageContainerFull]}
  remediation:
    kind: manual
    actions:
      - {action: tf-plan}
      - {action: tf-apply}
```

The first approval queues the plan; its run link is on the incident. Read the plan there, then approve (or
reject) the apply step. Keep `auto_approve` empty for `tf-apply`. Let the pipeline itself keep its own
protections (a protected environment with required reviewers on `apply`), so a leaked token cannot apply
alone.

## Credentials

Action credentials are separate from the read-only collector credentials: give each action a token that can
do exactly that one thing (one Argo CD project, one AWX template, one pipeline). `aiops-copilot doctor`
checks that each action's secrets are set without running anything.
