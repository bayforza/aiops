# Notifications

The copilot tells people about incidents through **channels**. Every channel has a `kind` (the tool), the
**events** it wants and optional **filters**. A message is rendered once per event and each channel formats
it for its tool. A channel that fails (a wrong URL, a missing secret, the tool is down) is logged, counted
in the UI and written to the audit log; it never stops an analysis.

```yaml
notify:
  ui_url: https://aiops.example.com      # messages link to the incident
notifications:
  - {name: ops-slack, kind: slack, url_env: AIOPS_SLACK_WEBHOOK_URL}
  - {name: oncall, kind: pagerduty, token_env: AIOPS_PD_ROUTING_KEY, severities: [critical]}
```

In the Helm chart the same list is `config.notifications`, and the secrets go in `secrets` (or your
existing Secret). Older configs with only `notify.webhook_url` keep working: that URL becomes one slack
channel named `default` that gets `incident.opened`.

The Notifications page lists the channels with sent / failed counters, the last error and a **Send test** button
(`POST /api/notifications/<name>/test`, operator role). `aiops-copilot doctor` checks that each channel's
secrets are set without sending anything.

## Events

| Event | When |
|---|---|
| `incident.opened` | An analysis finished. Includes root cause, evidence, the proposal and any PR opened during the analysis. |
| `incident.resolved` | The alert source said the alert cleared (the whole group), or an operator marked the incident resolved. Sent once. |
| `action.awaiting_approval` | An action waits for an operator in the UI (the approval flow, autonomy level 2). |
| `action.succeeded` / `action.failed` | An action ran later (after approval, or allow-listed at level 3). |
| `verification.worked` / `verification.failed` | The verification window after a fix ended. |

`events: ["*"]` means all of them. Without `events`, chat channels (slack, teams, email, webhook) get
`incident.opened`, `incident.resolved`, `action.awaiting_approval`, `action.failed`, `verification.failed`;
paging channels (grafana_irm, pagerduty, opsgenie) get `incident.opened` and `incident.resolved`, so a page
opens and closes with the incident. On a paging tool, other events open their own alert. Ticket channels (jira,
servicenow) get every event: the ticket gets a comment for each.

## Filters

All optional; empty means everything.

| Field | Matches |
|---|---|
| `severities` | `critical`, `warning`, `info` (after input normalisation, docs/inputs.md) |
| `namespaces` | the incident's namespace |
| `sources` | the input name the alert came from (`aiops_source`) |
| `categories` | RCA category: `oom`, `image_pull`, `config_error`, `bad_deploy`, `probe_failure`, ... |
| `min_confidence` | `incident.opened` only: skip analyses below this confidence |

## Channels

### Slack

Incoming webhook: create a Slack app, turn on Incoming Webhooks, add one to the channel and put its URL in
a secret.

```yaml
- {name: ops-slack, kind: slack, url_env: AIOPS_SLACK_WEBHOOK_URL}
```

Or a bot token (scope `chat:write`, invite the bot to the channel):

```yaml
- {name: ops-slack, kind: slack, token_env: AIOPS_SLACK_BOT_TOKEN, channel: "#ops-alerts"}
```

### Microsoft Teams

Office 365 connectors (the old Teams incoming webhooks) are retired. In the channel create a Workflow from
the template **"Post to a channel when a webhook request is received"** and use its URL. The copilot sends an
Adaptive Card (1.4) with the facts and an "Open in AIOps Copilot" button.

```yaml
- {name: sre-teams, kind: teams, url_env: AIOPS_TEAMS_WORKFLOW_URL}
```

### E-mail

Plain text through an SMTP relay. Port 587 with STARTTLS by default; `ssl: true` for port 465. Mails carry
the header `X-AIOps-Copilot: true`; an email input skips them.

```yaml
- name: mail
  kind: email
  smtp: {host: smtp.example.local, port: 587, username: aiops, password_env: AIOPS_SMTP_PASSWORD,
         from: aiops@example.local, to: [ops@example.local, dba@example.local]}
```

### Grafana IRM

Grafana OnCall OSS is archived; this targets Grafana Cloud IRM. Add a **Formatted webhook** integration and
put its URL in a secret. The incident id is the `alert_uid`, so `incident.resolved` (state `ok`) resolves
the alert group that `incident.opened` (state `alerting`) created. If the integration requires a token, put
a service account token with `alert-groups:write` in `token_env`.

```yaml
- {name: irm, kind: grafana_irm, url_env: AIOPS_IRM_WEBHOOK_URL}
```

### PagerDuty

Events API v2. Add an "Events API V2" integration to a service and put its integration (routing) key in a
secret. The dedup key is the incident id, so resolve closes the same PagerDuty incident.

```yaml
- {name: pagerduty, kind: pagerduty, token_env: AIOPS_PD_ROUTING_KEY, severities: [critical]}
```

### Opsgenie and Jira Service Management

Opsgenie Alert API with an API integration key (`GenieKey`). Use `url: https://api.eu.opsgenie.com` for the
EU instance. Opsgenie reaches end of support on 5 April 2027; for Jira Service Management Ops set
`url: https://api.atlassian.com/jsm/ops/api/<cloudId>`, `auth.username` to the Atlassian account's e-mail
and `token_env` to its API token. JSM closes alerts by id only, so on `incident.resolved` the copilot looks
the open alert up by its alias first.

```yaml
- {name: opsgenie, kind: opsgenie, token_env: AIOPS_OPSGENIE_KEY, url: https://api.eu.opsgenie.com}
```

### Jira and ServiceNow

One ticket per incident (group). `incident.opened` creates it; a later analysis of the same group, an action
or a verification adds a comment (Jira) or a work note (ServiceNow); `incident.resolved` and
`verification.worked` close it. The ticket is found again by the incident's dedup key, so nothing is stored on
the copilot's side and a ticket someone closed by hand is left alone. *Send test* creates a real ticket.

```yaml
- name: jira-ops
  kind: jira
  url: https://acme.atlassian.net            # Data Center: https://jira.example.local
  auth: {username: aiops@acme.io, password_env: AIOPS_JIRA_API_TOKEN}   # Data Center PAT: {token_env: ...}
  events: [incident.opened, incident.resolved, verification.failed]
  severities: [critical, warning]
  ticket:
    project: OPS
    issue_type: Task
    labels: [aiops]
    resolve_transition: Done                  # empty = comment only
    fields: {priority: {name: High}}          # any extra issue fields; {{ path }} placeholders work

- name: snow
  kind: servicenow
  url: https://acme.service-now.com
  auth: {username: svc_aiops, password_env: AIOPS_SNOW_PASSWORD}       # or token_env for an OAuth token
  ticket:
    table: incident
    fields: {assignment_group: Platform Operations, cmdb_ci: "{{ incident.target.workload }}"}
    resolve_fields: {state: "6", close_code: Solution provided, close_notes: "{{ text }}"}
```

- **Jira** uses REST API v2 with plain-text descriptions (Cloud and Data Center). The issue carries the labels
  `aiops-copilot` and `aiops-<incident>`; the copilot searches for an open issue with that label in the
  project. On Cloud it uses `/rest/api/2/search/jql` and falls back to `/search` on Data Center. The account
  needs *Browse*, *Create*, *Add comments* and, for `resolve_transition`, *Transition issues* in the project.
- **ServiceNow** uses the Table API. `correlation_id` holds the dedup key, so `active=true` tickets with it are
  updated instead of duplicated. Urgency and impact follow the severity (critical 1, warning 2, info 3).
  `close_code` choices differ between instances: set `resolve_fields` to yours. The account needs read, create
  and write on the table (the `itil` role, or a narrower custom role).

### Webhook (anything else)

A POST with a flat JSON body by default:

```json
{"aiops_copilot": "true", "event": "incident.opened", "alertname": "KubePodCrashLooping", "status": "firing",
 "severity": "critical", "title": "KubePodCrashLooping · shop/checkout-api", "text": "Root cause: ...",
 "namespace": "shop", "workload": "checkout-api", "category": "oom", "confidence": 0.9,
 "root_cause": "...", "incident_id": "20261208-100000-abc123", "url": "https://.../ui/#/incident/...",
 "dedup_key": "aiops-copilot:..."}
```

Or your own body with `template`. `{{ path }}` placeholders read from `event`, `title`, `text`, `severity`,
`status`, `url`, `dedup_key`, `note`, `incident` (the whole incident: `incident.analysis.root_cause`,
`incident.target.namespace`, ...), `alert` and `action`. A string that is only a placeholder keeps the
value's type (a list stays a list).

```yaml
- name: itsm
  kind: webhook
  url: https://itsm.example.local/api/now/table/incident
  auth: {username: aiops, password_env: AIOPS_ITSM_PASSWORD}   # or token_env, headers, ca_file
  events: [incident.opened]
  template:
    short_description: "{{ title }}"
    description: "{{ text }}\n{{ url }}"
    urgency: "{{ severity }}"
    correlation_id: "{{ dedup_key }}"
```

## No loops

Every notification carries the label or field `aiops_copilot` (PagerDuty custom details, Opsgenie tags,
Grafana IRM labels, the webhook body, the e-mail header). Inputs drop alerts that carry it, so a tool that is
both a notification target and an input (for example Opsgenie, or a webhook pointed back at a generic input)
does not open a new incident from the copilot's own message. Tools that strip custom fields before they call
their own webhooks (a PagerDuty v3 webhook carries only the incident) should not be both: route the
copilot's channel to a PagerDuty service that is not an input.
