# Sources

Every source is read-only and optional. A broken source is listed under "Collector errors" on the incident and
never stops the analysis. Secrets are read from environment variables named in the config.

| Source | Config | What it adds | Becomes |
|---|---|---|---|
| Kubernetes | `kubernetes` | Container states, events, rollouts | signals (OOMKilled, ImagePullBackOff, ...) |
| Prometheus / Thanos | `prometheus` | Memory vs limit, restarts, throttling, disk | metrics, signals |
| Loki | `loki` | Logs of the workload's pods | Drain3 log templates, signals |
| Elasticsearch / OpenSearch | `log_search` (`kind: elasticsearch` / `opensearch`) | Logs by namespace / workload / host fields | same as Loki |
| Graylog | `log_search` (`kind: graylog`) | Logs through the search API (stream id in `index`) | same as Loki |
| Tempo | `tracing` (`kind: tempo`) | Error traces of the service (TraceQL), failing dependency, p95 | `trace_downstream_errors` → dependency |
| Jaeger | `tracing` (`kind: jaeger`) | Error spans, failing service, error message | same |
| VMware vCenter | `vmware` | VM power state, ESXi host connection, datastore space | `vm_powered_off`, `host_disconnected`, `disk_full` → infrastructure |
| Nutanix Prism | `nutanix` | VM power state, AHV host state, critical Prism alerts | `vm_powered_off`, `host_disconnected`, `hypervisor_alarm` |
| PostgreSQL / MySQL | `database.targets` | Connection usage, long queries, lock waits, replica lag | `db_*` → database |
| Network | `network` | Interface errors/drops, TCP retransmits, CoreDNS failures, node Ready, blackbox probes | `network_errors`, `dns_failures`, ... → network |
| GitOps repo (local clone) | `gitops` | Commits touching the workload's manifests | recent changes |
| GitHub / GitLab | `git.repos` | Commits in application or infrastructure repos | recent changes |

Which alert labels point at which target: `namespace`, `pod`/`deployment` (workload), `node`/`host`/`instance`
(host), `vm`/`vm_name` (VM), `service`/`service_name`/`job` (service), `database`/`datname`/`db` (database).

## Least privilege

- **vCenter:** a role with only *Read-only*, assigned at the vCenter root, for a dedicated user.
- **Nutanix:** a Prism Central user with the *Viewer* role.
- **PostgreSQL:** `CREATE ROLE aiops_ro LOGIN PASSWORD '...' IN ROLE pg_monitor;` Sessions are opened with
  `default_transaction_read_only=on` and a 5 s statement timeout; only statistics views are queried.
- **MySQL / MariaDB:** `GRANT PROCESS, REPLICATION CLIENT ON *.* TO 'aiops_ro'@'%';` plus `SELECT` on
  `performance_schema`. The session is set read-only.
- **Elasticsearch / OpenSearch:** a role with `read` on the log indices. **Graylog:** a *Reader* user.
- **GitHub / GitLab:** a fine-grained read-only token (contents: read).

## Example

```yaml
log_search:
  enabled: true
  kind: opensearch
  url: https://opensearch.example.local:9200
  index: "app-logs-*"
  auth: {username: aiops_ro, password_env: AIOPS_OS_PASSWORD, ca_file: /etc/aiops-ca/ca.crt}
tracing:
  enabled: true
  kind: jaeger
  url: http://jaeger-query.observability.svc:16686
vmware:
  enabled: true
  url: https://vcenter.example.local
  username: aiops-ro@vsphere.local
nutanix:
  enabled: true
  url: https://prism-central.example.local:9440
  username: aiops-viewer
database:
  enabled: true
  targets:
    - {name: orders-db, engine: mysql, dsn: "host=mysql.db port=3306 user=aiops_ro", password_env: AIOPS_DB_ORDERS,
       workloads: [orders-api]}
network:
  enabled: true
git:
  repos:
    - {kind: gitlab, repo: platform/terraform, url: https://gitlab.example.local, token_env: GITLAB_TOKEN}
```
