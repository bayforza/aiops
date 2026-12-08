# Alert inputs

The copilot takes alerts from many tools at once. Each configured input has a name, a kind and its own
secret. Push inputs answer at `POST /webhook/<name>`; poll inputs read the tool's API or a mailbox. Every
input turns its tool's payload into the same alert model, so grouping, analysis, proposals and verification
do not care where an alert came from (decision: [ADR 0007](adr/0007-integrations.md)).

```
PagerDuty ─┐                                         ┌─ grouping ─ evidence ─ signals/memory ─ LLM ─ policy
Grafana  ──┤  /webhook/<name>  ┐                      │
Datadog  ──┤                   ├─ adapter ─ Alert ────┤  (source labels: aiops_source, aiops_source_kind)
Zabbix API ┴─ poll ────────────┤                      │
Mailbox ───── IMAP ────────────┘                      └─ the same incident when two tools report one problem
```

## Configuration

```yaml
inputs:
  - name: alertmanager          # POST /webhook/alertmanager
    kind: alertmanager
  - name: pagerduty             # POST /webhook/pagerduty
    kind: pagerduty
    signing_secret_env: AIOPS_PD_SIGNING_SECRET
  - name: dynatrace
    kind: dynatrace
    mode: poll
    url: https://abc123.live.dynatrace.com
    auth: {token_env: AIOPS_DT_TOKEN}
    interval_s: 60
    severities: [critical, warning]   # filters work for every input
```

| Field | Meaning |
|---|---|
| `name` | Lowercase, digits, `-`, `_`. The webhook path is `/webhook/<name>`. |
| `kind` | One of the kinds below. |
| `mode` | `webhook` (default) or `poll`. `email` always polls. |
| `token_env` | Push: the secret the tool sends as `Authorization: Bearer <value>`, or as `?token=<value>` when the tool cannot set headers (SNS, Azure, some legacy tools). Unset: `auth.webhook_token_env`, and open when that is unset too (lab only). |
| `signing_secret_env` | Push: HMAC secret for tools that sign requests (PagerDuty). |
| `url`, `auth`, `interval_s`, `index`, `query` | Poll: where and how often to read. `auth` is the same block the collectors use (`token_env`, `username`/`password_env`, `ca_file`, `headers`). |
| `mapping`, `items`, `resolved_values`, `severity_map` | Generic mapping; also overrides any preset field. |
| `labels` | Constant labels added to every alert from this input (`cluster: dc01`, `team: payments`). |
| `namespaces`, `exclude_namespaces`, `severities` | Filters, applied after severity is normalised to `critical`, `warning`, `info`. |

Older configs keep working: when `inputs` is empty, `alert_source` describes one Alertmanager input
(`mode: webhook` or `mode: poll`).

Every alert gets two labels: `aiops_source` (the input's name) and `aiops_source_kind`. The Inputs page lists
the inputs with their settings, counters and last error; the Alerts page filters its table by input. `GET /api/inputs` returns the
same. Severities are mapped to `critical`, `warning` or `info` (P1/P2, Sev0/Sev1, High, Disaster →
critical; P3, Sev2, Average, Warning → warning; the rest → info); the tool's own value stays in
`severity_raw`.

Labels other tools use for the target are renamed to the ones the copilot reads: `kube_namespace`,
`k8s.namespace.name`, `namespace_name` → `namespace`; `pod_name`, `k8s.pod.name` → `pod`;
`kube_deployment` → `deployment`; `hostname`, `host.name` → `host`; `service.name` → `service`.

**No loops.** Notifications the copilot sends carry the label `aiops_copilot`. An alert that comes back
with that label (the copilot notified PagerDuty, and PagerDuty is also an input) is dropped.

## Kinds

| Kind | How | What it reads |
|---|---|---|
| `alertmanager` | push, poll | Alertmanager webhook (`alerts` list); poll: `/api/v2/alerts` |
| `grafana` | push | Grafana Alerting webhook contact point (Grafana-managed alerts) |
| `pagerduty` | push | v3 webhook subscription: `incident.triggered`, `incident.reopened`, `incident.resolved` |
| `opsgenie` | push | Opsgenie / JSM Operations webhook integration: actions `Create` and `Close` |
| `datadog` | push | Webhooks integration with the payload below |
| `dynatrace` | push, poll | Problem notification (custom integration) with the payload below; poll: Problems API v2 |
| `splunk` | push | Webhook alert action (search name and first result). Splunk sends no recovery. |
| `zabbix` | push, poll | Webhook media type with the script below; poll: `problem.get` (Zabbix 6.4+ API token) |
| `elasticsearch` | push, poll | Kibana alerting webhook connector with the body below; poll: alerts-as-data index `.alerts-*` |
| `opensearch` | push, poll | Alerting monitor custom webhook with the message below; poll: `_plugins/_alerting/monitors/alerts` |
| `azure_monitor` | push | Action group webhook with the common alert schema |
| `cloudwatch` | push | CloudWatch alarm → SNS topic → HTTPS subscription (confirmed automatically) |
| `gcp_monitoring` | push | Cloud Monitoring webhook notification channel |
| `generic` | push | Any JSON: fields found by `mapping` |
| `email` | IMAP | Unseen mails matched by regex rules |

New Relic, Nagios/Icinga and other tools can use `generic` today. GitHub, GitLab, Jenkins and Azure DevOps
are deployment and change sources, not alert sources: they come in as collectors and actions. A failed
pipeline can still be sent to a `generic` input.

## Setting up each tool

The URL is `https://<copilot host>/webhook/<name>` through the ingress, or
`http://aiops-copilot.<namespace>.svc:8080/webhook/<name>` from inside the cluster. Put the token in the
Authorization header where the tool allows it.

**Alertmanager**

```yaml
receivers:
  - name: aiops-copilot
    webhook_configs:
      - url: http://aiops-copilot.aiops.svc:8080/webhook/alertmanager
        send_resolved: true
        http_config: {authorization: {credentials_file: /etc/alertmanager/secrets/aiops-token}}
```

**Grafana Alerting.** Contact point of type Webhook, URL `/webhook/grafana`, Authorization header
credentials = the token. No custom payload: the default body is read.

**PagerDuty.** Integrations → Generic Webhooks (v3) → New webhook, URL `/webhook/pagerduty?token=<token>`,
events `incident.triggered`, `incident.reopened`, `incident.resolved`. Copy the signing secret it shows into
`signing_secret_env`; requests with a wrong `X-PagerDuty-Signature` are refused.

**Opsgenie / JSM Operations.** Webhook integration, URL `/webhook/opsgenie`, add the header
`Authorization: Bearer <token>`, alert actions Create and Close. Opsgenie support ends on 5 April 2027; its
alert API continues under Jira Service Management Operations, and the same payload is read.

**Datadog.** Integrations → Webhooks, URL `/webhook/datadog`, custom header `Authorization: Bearer <token>`,
payload:

```json
{"title": "$EVENT_TITLE", "transition": "$ALERT_TRANSITION", "priority": "$ALERT_PRIORITY",
 "alert_id": "$ALERT_ID", "cycle": "$ALERT_CYCLE_KEY", "host": "$HOSTNAME", "tags": "$TAGS",
 "body": "$EVENT_MSG", "link": "$LINK", "date": "$DATE"}
```

Mention `@webhook-<name>` in the monitors. `Recovered` resolves; `kube_namespace`/`kube_deployment` tags
become the target.

**Dynatrace (push).** Settings → Integration → Problem notifications → Custom integration, URL
`/webhook/dynatrace`, header `Authorization: Bearer <token>`, payload:

```json
{"ProblemID": "{PID}", "ProblemTitle": "{ProblemTitle}", "State": "{State}",
 "ProblemSeverity": "{ProblemSeverity}", "ProblemImpact": "{ProblemImpact}",
 "ImpactedEntity": "{ImpactedEntity}", "ProblemURL": "{ProblemURL}", "Tags": "{Tags}",
 "ProblemDetailsText": "{ProblemDetailsText}"}
```

Leave "Call webhook if new events merge into existing problems" unticked; `RESOLVED` resolves.
**Dynatrace (poll):** an API token with `problems.read`; `token_env` may hold the bare token
(sent as `Api-Token <token>`) or a full `Bearer ...` value for platform tokens.

**Splunk.** Alert → Add Actions → Webhook, URL `/webhook/splunk?token=<token>`. Include the fields you want
as labels (`host`, `namespace`, `service`, `severity`) in the search results. Splunk sends no recovery; the
alert is deduplicated by search name and host and the incident is closed by hand or by verification.

**Zabbix (push).** Alerts → Media types → Create, type Webhook, parameters `url`, `token`,
`event_id={EVENT.ID}`, `event_value={EVENT.VALUE}`, `event_name={EVENT.NAME}`,
`severity={EVENT.SEVERITY}`, `host={HOST.NAME}`, `tags={EVENT.TAGSJSON}`, `opdata={EVENT.OPDATA}`, script:

```javascript
var p = JSON.parse(value);
var req = new HttpRequest();
req.addHeader('Content-Type: application/json');
req.addHeader('Authorization: Bearer ' + p.token);
req.post(p.url, JSON.stringify({event_id: p.event_id, value: p.event_value, name: p.event_name,
  severity: p.severity, host: p.host, tags: p.tags, opdata: p.opdata}));
if (req.getStatus() >= 300) { throw 'AIOps Copilot answered HTTP ' + req.getStatus(); }
return 'OK';
```

Use it in an action with problem and recovery operations. **Zabbix (poll):** an API token for a user with
read access to the host groups.

**Kibana alerting.** Connector type Webhook, URL `/webhook/<name>`, header `Authorization: Bearer <token>`.
In the rule's action choose "For each alert", run on status change, and add the same action for
"Recovered", body:

```json
{"rule": "{{rule.name}}", "rule_id": "{{rule.id}}", "alert_id": "{{alert.id}}",
 "action_group": "{{alert.actionGroup}}", "reason": "{{context.reason}}", "url": "{{rule.url}}",
 "date": "{{date}}", "tags": "{{rule.tags}}"}
```

Tag rules with `severity:critical` and `namespace:<ns>`. **Poll:** a read-only user on `.alerts-*`.

**OpenSearch alerting.** Notification channel of type Custom webhook, URL `/webhook/<name>`, header
`Authorization: Bearer <token>`, trigger message:

```json
{"monitor": "{{ctx.monitor.name}}", "monitor_id": "{{ctx.monitor._id}}", "trigger": "{{ctx.trigger.name}}",
 "severity": "{{ctx.trigger.severity}}", "state": "{{ctx.alert.state}}", "alert_id": "{{ctx.alert.id}}",
 "period_end": "{{ctx.periodEnd}}"}
```

**Azure Monitor.** Action group → Webhook, URL `/webhook/azure?token=<token>`, "Enable the common alert
schema" on. Dimensions of metric alerts (namespace, pod on AKS) become labels.

**AWS CloudWatch.** SNS topic → subscription, protocol HTTPS, endpoint `/webhook/aws?token=<token>`. The
copilot confirms the subscription itself, but only follows an `https://sns.<region>.amazonaws.com` URL.
ALARM fires, OK resolves, INSUFFICIENT_DATA is ignored. Container Insights dimensions (`Namespace`,
`PodName`, `ClusterName`) become the target.

**Google Cloud Monitoring.** Notification channel of type Webhook, URL `/webhook/gcp?token=<token>`.
Resource labels (`namespace_name`, `pod_name`, `container_name`) become the target.

**E-mail.** For tools that can only send mail:

```yaml
- name: legacy-mail
  kind: email
  imap: {host: mail.example.local, username: aiops-alerts, password_env: AIOPS_IMAP_PASSWORD}
  interval_s: 60
  rules:
    - from: nagios@example.local
      subject: '^\[(?P<severity>\w+)\] (?P<alertname>.+) on (?P<host>\S+)$'
      resolved_subject: '^\[RECOVERY\] (?P<alertname>.+) on (?P<host>\S+)$'
      body: 'namespace=(?P<namespace>\S+)'
      labels: {team: ops}
```

Named groups become labels; `alertname` is required (the subject is used otherwise). A recovery mail resolves
the alert with the same name and host. Use a dedicated mailbox; read mails are marked seen.

**Generic.** Any tool that can post JSON:

```yaml
- name: custom-tool
  kind: generic
  token_env: AIOPS_CUSTOM_TOKEN
  items: $.events              # optional: a list of alerts in one request
  mapping:
    alertname: $.title
    status: $.state            # values in resolved_values (and ok, resolved, closed, recovered) resolve
    severity: $.priority
    id: $.key                  # the same id on the firing and the resolving request
    namespace: $.context.ns    # any other key becomes a label
    team: payments             # a value without $ is a constant
    annotations.runbook: $.doc # annotations.<key> becomes an annotation
    tags: $.tags               # "k:v" tags or a {k: v} object, merged into the labels
  resolved_values: [cleared]
  severity_map: {urgent: critical}
```

Without `mapping`, the body's top-level fields are read as they are: `alertname`, `status`, `severity`,
`summary`, `description`, `id`, and every other string or number as a label:

```bash
curl -X POST http://localhost:8080/webhook/generic -H 'content-type: application/json' \
  -d '{"alertname": "QueueBacklog", "severity": "warning", "namespace": "demo", "deployment": "checkout-api"}'
```

## Security

- A separate token per input; `?token=` only for tools that cannot send headers (it can end up in proxy logs).
- PagerDuty signatures are verified. Bodies over 1 MiB are refused. Every request is answered quickly and
  analysed in the background.
- Poll inputs only read. Use read-only API users: Zabbix user with read on the host groups, Dynatrace token
  with `problems.read`, Elasticsearch role with `read` on `.alerts-*`, OpenSearch `alerting_read_access`.
- SaaS tools reach the copilot through the ingress; restrict it to their published source addresses where
  your ingress allows. `networkPolicy.allowCIDRs` admits on-premises senders that bypass the ingress.
