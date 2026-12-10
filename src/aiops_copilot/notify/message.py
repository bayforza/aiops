"""What a notification says: one Message per event, rendered once and formatted by each channel."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..inputs.base import LOOP_LABEL, SOURCE_LABEL, get_path
from ..models import ActionRecord, ActionStep, Incident

_TITLES = {
    "incident.opened": "{alert} · {where}",
    "incident.resolved": "Resolved: {alert} · {where}",
    "action.awaiting_approval": "Approval needed: {action} for {alert} · {where}",
    "action.succeeded": "Action succeeded: {action} for {alert} · {where}",
    "action.failed": "Action failed: {action} for {alert} · {where}",
    "verification.worked": "Fix verified: {alert} · {where}",
    "verification.failed": "Fix did not hold: {alert} · {where}",
    "test": "Test notification from AIOps Copilot",
}


@dataclass
class Message:
    event: str
    title: str
    text: str  # plain text, several lines
    severity: str  # critical | warning | info
    status: str  # firing | resolved
    dedup_key: str  # one per incident (group): paging tools open and close the same alert with it
    url: str | None = None  # the incident in the copilot UI
    facts: list[tuple[str, str]] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)  # for webhook templates
    incident_id: str | None = None  # buttons (slack, teams) act on this incident

    @property
    def resolved(self) -> bool:
        return self.status == "resolved"


def where(incident: Incident) -> str:
    t = incident.target
    obj = t.workload or t.pod or t.vm or t.host or t.service or t.database or "?"
    return f"{t.namespace}/{obj}" if t.namespace else obj


def _action_line(a: ActionRecord) -> str | None:
    if a.kind == "pull_request":
        return f"Pull request {a.status}: {a.url or a.detail}"
    if a.kind == "dry_run_patch":
        return f"Patch preview {a.status}: {a.detail}"
    if a.kind not in ("notify", "skipped"):
        return f"{a.kind} {a.status}: {a.url or a.detail}"
    return None


def step_record(step: ActionStep) -> ActionRecord:
    """An action plan step as the record notifications and the incident's action list show."""
    return ActionRecord(kind=f"{step.action} ({step.kind})", status=step.status, detail=step.detail or
                        ", ".join(f"{k}={v}" for k, v in step.params.items())[:300], url=step.url)


def render(event: str, incident: Incident, ui_url: str | None = None, action: ActionRecord | None = None,
           note: str | None = None) -> Message:
    a = incident.analysis
    alert = incident.alert
    severity = alert.labels.get("severity", "warning")
    if severity not in ("critical", "warning", "info"):
        severity = "warning"
    status = "resolved" if event in ("incident.resolved", "verification.worked") else "firing"
    title = _TITLES.get(event, event).format(alert=alert.name, where=where(incident),
                                             action=action.kind if action else "action")
    lines: list[str] = []
    if event == "incident.opened":
        lines.append(f"Root cause: {a.root_cause or 'unknown'}")
        lines += [f"• {e}" for e in a.evidence[:4]]
        if incident.injection:
            lines.append("⚠ Possible prompt injection in the collected data; automatic steps are off.")
        if a.remediation.kind != "none":
            lines.append(f"Proposal ({a.remediation.kind}): {a.remediation.description}")
        lines += [line for act in incident.actions if (line := _action_line(act))]
        for st in incident.action_plan:
            who = " (allow-listed, ran without approval)" if st.auto else ""
            lines.append(f"Action {st.action} ({st.kind}): {st.status}{who}{': ' + st.detail if st.detail else ''}")
    elif action is not None:
        lines.append(_action_line(action) or f"{action.kind} {action.status}: {action.detail}")
    elif event.startswith("verification."):
        v = incident.verification or {}
        lines.append(v.get("reason") or event)
        lines.append(f"Root cause was: {a.root_cause or 'unknown'}")
    else:
        lines.append(f"Root cause: {a.root_cause or 'unknown'}")
    if note:
        lines.append(note)
    url = f"{ui_url.rstrip('/')}/ui/#/incident/{incident.id}" if ui_url else None
    facts = [("Severity", severity), ("Category", a.category.value), ("Confidence", f"{a.confidence:.0%}"),
             ("Source", alert.labels.get(SOURCE_LABEL, "alertmanager")), ("Incident", incident.id)]
    dedup = f"aiops-copilot:{incident.group_id or incident.id}"
    msg = Message(event=event, title=title, text="\n".join(lines), severity=severity, status=status,
                  dedup_key=dedup, url=url, facts=facts, incident_id=incident.id)
    msg.context = {
        "event": event, "title": title, "text": msg.text, "severity": severity, "status": status, "url": url,
        "dedup_key": dedup, "incident": incident.model_dump(mode="json"), "alert": alert.model_dump(mode="json"),
        "action": action.model_dump(mode="json") if action else None, "note": note, LOOP_LABEL: "true",
    }
    return msg


def sample_message(ui_url: str | None = None) -> Message:
    msg = Message(event="test", title=_TITLES["test"], text="If you can read this, the channel works.",
                  severity="info", status="firing", dedup_key="aiops-copilot:test", url=ui_url)
    msg.context = {"event": "test", "title": msg.title, "text": msg.text, "severity": "info", "status": "firing",
                   "url": ui_url, "dedup_key": msg.dedup_key, "incident": {},
                   "alert": {"labels": {"alertname": "AIOpsCopilotTest"}}, "action": None,
                   "note": None, LOOP_LABEL: "true"}
    return msg


_PLACEHOLDER = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def fill(template: Any, context: dict[str, Any]) -> Any:
    """Fill {{ path }} placeholders in a JSON-like template. A string that is only one placeholder keeps the
    value's type (a list stays a list); placeholders inside a longer string become text."""
    if isinstance(template, dict):
        return {fill(k, context): fill(v, context) for k, v in template.items()}
    if isinstance(template, list):
        return [fill(v, context) for v in template]
    if not isinstance(template, str):
        return template
    whole = _PLACEHOLDER.fullmatch(template.strip())
    if whole:
        return get_path(context, whole.group(1))
    return _PLACEHOLDER.sub(lambda m: "" if (v := get_path(context, m.group(1))) is None else str(v), template)
