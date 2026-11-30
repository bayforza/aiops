"""Pull mode: read active alerts from the Alertmanager v2 API.

Used when Alertmanager cannot reach the copilot (a live cluster, the copilot on an operator workstation).
Only GET requests are made; the cluster's Alertmanager configuration is not touched.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .config import AlertSourceConfig
from .models import Alert

log = logging.getLogger("aiops.alertsource")


def from_v2(item: dict[str, Any]) -> Alert:
    """Alertmanager /api/v2/alerts item -> the webhook Alert model."""
    return Alert(
        status="firing",
        labels=item.get("labels") or {},
        annotations=item.get("annotations") or {},
        startsAt=item.get("startsAt"),
        fingerprint=item.get("fingerprint"),
    )


def wanted(alert: Alert, cfg: AlertSourceConfig) -> bool:
    ns = alert.labels.get("namespace")
    if cfg.namespaces and ns not in cfg.namespaces:
        return False
    if ns and ns in cfg.exclude_namespaces:
        return False
    if cfg.severities and alert.labels.get("severity") not in cfg.severities:
        return False
    return True


class AlertmanagerPoller:
    def __init__(self, cfg: AlertSourceConfig, client: httpx.AsyncClient | None = None):
        from .httpclient import build_client

        self.cfg = cfg
        self.url = cfg.alertmanager_url.rstrip("/")
        self.client = client or build_client(cfg.auth)
        self._active: dict[str, Alert] = {}

    async def fetch(self) -> list[Alert]:
        include = "true" if self.cfg.include_silenced else "false"
        resp = await self.client.get(f"{self.url}/api/v2/alerts", params={
            "active": "true", "silenced": include, "inhibited": include, "unprocessed": "false"})
        resp.raise_for_status()
        alerts = [from_v2(item) for item in resp.json()]
        return [a for a in alerts if wanted(a, self.cfg)]

    async def poll_once(self) -> tuple[list[Alert], list[Alert]]:
        """New firing alerts since the last poll, and alerts that disappeared (sent back as resolved)."""
        current = {}
        for alert in await self.fetch():
            key = alert.fingerprint or str(sorted(alert.labels.items()))
            current[key] = alert
        new = [a for k, a in current.items() if k not in self._active]
        gone = [a.model_copy(update={"status": "resolved"}) for k, a in self._active.items() if k not in current]
        self._active = current
        return new, gone
