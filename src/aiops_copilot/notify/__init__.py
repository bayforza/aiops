"""Notifications: one interface, many channels (docs/notifications.md, docs/adr/0007-integrations.md).

The pipeline and the server publish events (incident.opened, incident.resolved, action.*, verification.*);
the hub renders one Message per event and hands it to every channel that wants it. A failing channel is
logged and recorded, never raised: a broken Slack webhook must not stop an analysis.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..config import NotificationConfig, Settings
from ..inputs.base import SOURCE_LABEL
from ..models import ActionRecord, Incident, utcnow
from .channels import CHANNELS, Channel, NotificationError
from .message import Message, render, sample_message, step_record

log = logging.getLogger("aiops.notify")

__all__ = ["NotificationHub", "Message", "render", "step_record", "NotificationError"]


class NotificationHub:
    def __init__(self, channels: list[NotificationConfig], ui_url: str | None = None,
                 client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(timeout=10)
        self.ui_url = ui_url
        self.channels: list[Channel] = [CHANNELS[c.kind](c, self.client) for c in channels if c.enabled]
        self.state: dict[str, dict[str, Any]] = {
            ch.cfg.name: {"kind": ch.cfg.kind, "events": ch.events, "sent": 0, "failed": 0, "last_ok": None,
                          "last_error": None} for ch in self.channels}

    @classmethod
    def from_settings(cls, s: Settings, client: httpx.AsyncClient | None = None) -> NotificationHub:
        return cls(s.effective_notifications(), ui_url=s.notify.ui_url, client=client)

    @staticmethod
    def wants(ch: Channel, event: str, incident: Incident) -> bool:
        c = ch.cfg
        if event not in ch.events:
            return False
        labels = incident.alert.labels
        if c.severities and labels.get("severity") not in c.severities:
            return False
        if c.namespaces and incident.target.namespace not in c.namespaces:
            return False
        if c.sources and labels.get(SOURCE_LABEL, "alertmanager") not in c.sources:
            return False
        if c.categories and incident.analysis.category.value not in c.categories:
            return False
        return not (event == "incident.opened" and incident.analysis.confidence < c.min_confidence)

    async def _deliver(self, ch: Channel, msg: Message) -> ActionRecord:
        st = self.state[ch.cfg.name]
        try:
            await ch.send(msg)
        except (NotificationError, httpx.HTTPError) as exc:
            detail = str(exc) or type(exc).__name__
            st.update(failed=st["failed"] + 1, last_error=f"{msg.event}: {detail}"[:300])
            log.warning("notification %s (%s) failed: %s", ch.cfg.name, msg.event, detail)
            return ActionRecord(kind="notify", status="failed", detail=f"{ch.cfg.name}: {detail}"[:500])
        st.update(sent=st["sent"] + 1, last_ok=utcnow().isoformat())
        return ActionRecord(kind="notify", status="sent", detail=f"{ch.cfg.name} ({ch.cfg.kind}): {msg.event}")

    async def publish(self, event: str, incident: Incident, action: ActionRecord | None = None,
                      note: str | None = None) -> list[ActionRecord]:
        """Send one event to every channel that wants it. Returns one record per channel tried."""
        msg = render(event, incident, self.ui_url, action=action, note=note)
        targets = [ch for ch in self.channels if self.wants(ch, event, incident)]
        if not targets:
            if event == "incident.opened":
                log.info("incident %s\n%s\n%s", incident.id, msg.title, msg.text)
                return [ActionRecord(kind="notify", status="logged",
                                     detail="no notification channel for this incident")]
            return []
        return [await self._deliver(ch, msg) for ch in targets]

    async def send(self, incident: Incident) -> list[ActionRecord]:
        return await self.publish("incident.opened", incident)

    async def test(self, name: str) -> ActionRecord | None:
        ch = next((c for c in self.channels if c.cfg.name == name), None)
        if ch is None:
            return None
        return await self._deliver(ch, sample_message(self.ui_url))

    def summary(self) -> list[dict[str, Any]]:
        return [{"name": n, **st} for n, st in self.state.items()]
