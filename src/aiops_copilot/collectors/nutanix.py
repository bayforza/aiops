"""Nutanix: the VM and AHV host under the alert and open Prism alerts (Prism Central v3, Prism v2 alerts).

Read-only: the list endpoints are POSTs by API design but change nothing. Use a viewer account.
"""

from __future__ import annotations

import os

import httpx

from ..config import NutanixConfig
from ..models import Alert, Finding, IncidentContext, Target
from .base import Window

_CRITICAL = {"kCritical", "critical", "CRITICAL"}


class NutanixCollector:
    name = "nutanix"

    def __init__(self, cfg: NutanixConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        verify: str | bool = cfg.ca_file or cfg.verify_tls
        auth = (cfg.username or "", os.environ.get(cfg.password_env, ""))
        self.client = client or httpx.AsyncClient(base_url=cfg.url.rstrip("/"), timeout=20, verify=verify, auth=auth)

    async def _list(self, kind: str, flt: str | None = None) -> list[dict]:
        body = {"kind": kind, "length": 50, **({"filter": flt} if flt else {})}
        resp = await self.client.post(f"/api/nutanix/v3/{kind}s/list", json=body)
        resp.raise_for_status()
        return resp.json().get("entities", [])

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        vm_name = target.vm
        try:
            if vm_name:
                for vm in await self._list("vm", f"vm_name=={vm_name}"):
                    res = vm.get("status", {}).get("resources", {})
                    state = res.get("power_state")
                    name = vm.get("status", {}).get("name", vm_name)
                    if state and state != "ON":
                        ctx.findings.append(Finding(source=self.name, kind="vm_powered_off", weight=0.9,
                                                    detail=f"VM {name} power state {state}"))
                    host = (res.get("host_reference") or {}).get("name")
                    if host:
                        ctx.events.append(f"Nutanix: VM {name} runs on host {host}")
            for h in await self._list("host"):
                st = h.get("status", {})
                state = (st.get("resources") or {}).get("host_state") or st.get("state")
                if state and str(state).upper() not in ("NORMAL", "COMPLETE", "ONLINE"):
                    ctx.findings.append(Finding(source=self.name, kind="host_disconnected", weight=0.85,
                                                detail=f"AHV host {st.get('name')} state {state}"))
            resp = await self.client.get("/PrismGateway/services/rest/v2.0/alerts",
                                         params={"resolved": "false", "count": 20})
            if resp.status_code == 200:
                for a in resp.json().get("entities", []):
                    sev = a.get("severity", "")
                    msg = a.get("message", "")
                    for k, v in zip(a.get("context_types", []), a.get("context_values", []), strict=False):
                        msg = msg.replace("{" + k + "}", str(v))
                    if sev in _CRITICAL and (not vm_name or vm_name in msg or not target.namespace):
                        ctx.findings.append(Finding(source=self.name, kind="hypervisor_alarm", weight=0.7,
                                                    detail=f"Prism alert ({sev}): {msg[:240]}"))
        except (httpx.HTTPError, ValueError) as exc:
            ctx.errors.append(f"nutanix: {exc}")
