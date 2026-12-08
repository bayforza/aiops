# More sources: the `collectors` list

The copilot already reads Kubernetes, Prometheus and Loki, and optionally the blocks in
[docs/sources.md](sources.md) (vCenter, Nutanix, databases, network, Elasticsearch / OpenSearch / Graylog,
Tempo / Jaeger, Git repositories). Those blocks keep working. Further sources go in one list,
`collectors`, one entry per system, all read-only:

| Kind | Data | What it adds |
|---|---|---|
| `argocd` | changes, state | Sync history of the application, OutOfSync / Degraded / failed sync |
| `flux` | changes, state | HelmRelease history, Kustomization applied revision, not-ready objects |
| `splunk` | logs | Lines from an SPL search |
| `datadog` | logs, metrics | Log search; metric queries summarised as last / max / min |
| `dynatrace` | logs, problems | Log search; open problems that affect the workload, with the root cause entity |
| `github_actions` | changes | Workflow runs |
| `gitlab_ci` | changes | Pipelines |
| `jenkins` | changes | Builds of a job |
| `azure_devops` | changes | Pipeline (build) runs |

What a source finds goes where the analysis already looks: changes next to Kubernetes rollouts and Git
commits, log lines into the same Drain3 summary as Loki's, metrics into the metric table, and facts into
**findings**, which become signals:

| Signal | Means | Used for |
|---|---|---|
| `recent_deploy` | A sync, Helm release or deploy pipeline finished inside the analysis window | With a crash loop: `bad_deploy`, like a Kubernetes rollout |
| `gitops_out_of_sync` | The live state differs from Git (changed by hand, or a sync is pending) | With a crash loop: `bad_deploy`; the fix is to sync back to Git |
| `gitops_degraded`, `gitops_sync_failed` | Argo CD health Degraded / Missing, a failed sync, a Flux object not ready | Evidence |
| `pipeline_failed` | The newest run in the lookback failed | Evidence |
| `dynatrace_problem` | An open Dynatrace problem affects the workload | Evidence |

## One entry serves every incident

`params` are filled from the incident: `{{ target.workload }}`, `{{ target.namespace }}`, `{{ target.host }}`,
`{{ labels.<label> }}`. When a param comes out empty (an incident without a workload, say) the source is
skipped for that incident. `namespaces` and `workloads` limit a source to some incidents.
`lookback_minutes` (default 180) is how far before the alert changes are read; `max_lines` caps log lines.

```yaml
collectors:
  - name: argocd
    kind: argocd
    url: https://argocd.example.local
    token_env: AIOPS_ARGOCD_RO_TOKEN
    params: {application: "{{ target.workload }}"}
```

A failing source never stops an analysis: the error is listed under "Collector errors" on the incident.
`aiops-copilot doctor` checks that each source's secrets are set.

## Per kind

**argocd**: `url`, `token_env` (an account with `applications, get`). params: `application`,
`app_namespace`. If the token cannot see the application, the source adds nothing.

**flux**: reads `Kustomization` or `HelmRelease` objects with the copilot's own Kubernetes access (the chart's
read-only role includes `get`/`list` on them). params: `kind`, `name`, `namespace`.

**splunk**: `url` (management port, usually 8089), `token_env` (a Splunk authentication token with search
rights on the index), or `auth.username` + `auth.password_env`. params: `query`, the SPL filter, e.g.
`index=k8s namespace="{{ target.namespace }}" "{{ target.workload }}"`.

**datadog**: `url` (your site, e.g. `https://api.datadoghq.eu`), `token_env` (API key), `app_key_env`
(application key with `logs_read_data`, `timeseries_query`). params: `logs_query` (default
`kube_namespace:<ns> kube_deployment:<workload>`), `metrics` (name → query).

**dynatrace**: `url` (environment URL), `token_env` (`logs.read`, `problems.read`). params: `logs_query`
(default by `k8s.namespace.name` and `k8s.deployment.name`), `entity_selector` (without it, problems are
matched by the workload name in the title or affected entities).

**github_actions**: `token_env` (fine-grained, Actions: read); `url` for GitHub Enterprise. params: `repo`,
`workflow` (optional), `branch`, `deploy`.

**gitlab_ci**: `url`, `token_env` (`read_api`). params: `project`, `ref`, `name`, `deploy`.

**jenkins**: `url`, `auth.username` + `auth.password_env` (API token). params: `job` (`folder/job`), `deploy`.

**azure_devops**: `url` (`https://dev.azure.com/<org>`), `token_env` (PAT, Build: read). params: `project`,
`definitions` (ids), `deploy`.

`deploy` names the workflows, jobs or pipeline definitions that deploy (`"*"` = all of them); their
successful runs inside the analysis window become `recent_deploy`.
