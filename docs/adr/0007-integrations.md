# ADR 0007: Open interfaces for inputs, collectors, actions and notifications; approved actions

- **Status:** Accepted, 2026-12-08
- **Decider:** Bayram Karagöz

## Context

Alerts reached the copilot only from Alertmanager (webhook or poll), proposals ended as a GitOps pull request,
and notifications went to one Slack-compatible webhook. Organisations run many alerting tools at once
(Alertmanager, Grafana, PagerDuty, Opsgenie / JSM, Datadog, Dynatrace, Splunk, Zabbix, Elastic, cloud
monitors, plain e-mail), deliver changes through Argo CD, Flux, Ansible and CI pipelines (Jenkins, Azure
DevOps, GitHub Actions, GitLab CI), and notify through Slack, Teams, e-mail, Grafana IRM and paging tools.
A pull request alone does not fix anything until something syncs or runs it.

## Decision

1. **Four interfaces, thin adapters.** Inputs (`InputAdapter`: a tool's payload → `Alert`), collectors (by
   data type: metrics, logs, traces, events, infrastructure, databases, changes), actions (`Action`) and
   notifications (`Channel`, behind `NotificationHub`); actions run through `ActionRunner` (docs/actions.md).
   Each tool is a small adapter selected by `kind:` in a list in the config and in
   the Helm values. The analysis core (grouping, signals, memory, models, evidence score, policy) does not
   change.
2. **One webhook endpoint per input, not one generic endpoint and not one service per tool.** A generic
   endpoint cannot read fixed payloads that tools will not change (PagerDuty, Azure, SNS); a service per tool
   repeats the same work. `POST /webhook/<name>` picks the adapter by the input's name, with its own token
   or signature. Tools whose webhook body the user writes (Datadog, Dynatrace, Zabbix, Kibana, OpenSearch)
   are mapping presets with a documented template; any other tool uses the `generic` JSONPath mapping
   without new code. Tools that cannot reach the copilot are polled; tools that can only send mail are read
   over IMAP. Every alert is labelled with its input, and the correlator joins reports of one problem from
   several tools into one incident.
3. **Actions run, but only after approval by default.** This replaces the rule "proposals, never actions"
   (ADR 0001, 0004). Autonomy levels: 0 notify, 1 open PR/MR, 2 run an action after an operator approves it
   in the UI, 3 run allow-listed runbook + action pairs without waiting (on a live environment only with
   `environment.allow_auto_actions`). Changes always go through the organisation's delivery systems (Git,
   Argo CD, Flux, AWX, CI pipelines), never through `kubectl apply` or `exec` by the copilot, so they appear
   in those systems' own history. Action credentials are separate from the read-only collector credentials;
   every step and its approver is in the hash-chained audit log.
4. **Notifications follow events and filters** (incident opened/resolved, action awaiting approval,
   action result, verification result; by severity, namespace, input, category). Notifications carry the
   label `aiops_copilot`, and inputs drop alerts with it, so a tool that is both a notification target and an
   input cannot loop.

## Consequences

- (+) A new alerting tool is usually a mapping, not a release; one copilot serves mixed estates.
- (+) A fix can go from PR to sync to verification without leaving the copilot, with a person approving.
- (-) More adapters to maintain; each is tested against recorded payloads and is off unless configured.
- (-) Running actions makes the copilot a privileged system. Mitigations: approval by default, allow-lists,
  separate credentials, live-environment guardrail, audit.
