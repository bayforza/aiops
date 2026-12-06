"""vCenter: the VM and ESXi host under the alert, and datastore space (vSphere Automation REST API).

Read-only: a session is opened with a read-only vCenter role and only GET calls are made. Needs vCenter
7.0 Update 2 or later (the /api endpoints).
"""

from __future__ import annotations

import os

import httpx

from ..config import VMwareConfig
from ..models import Alert, Finding, IncidentContext, Target
from .base import Window


class VMwareCollector:
    name = "vmware"

    def __init__(self, cfg: VMwareConfig, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        verify: str | bool = cfg.ca_file or cfg.verify_tls
        self.client = client or httpx.AsyncClient(base_url=cfg.url.rstrip("/"), timeout=20, verify=verify)
        self._session: str | None = None

    async def _login(self) -> None:
        password = os.environ.get(self.cfg.password_env, "")
        resp = await self.client.post("/api/session", auth=(self.cfg.username or "", password))
        resp.raise_for_status()
        self._session = resp.json()

    async def _get(self, path: str, params: dict | None = None):
        if self._session is None:
            await self._login()
        resp = await self.client.get(path, params=params, headers={"vmware-api-session-id": self._session or ""})
        if resp.status_code == 401:  # session expired: one new login
            await self._login()
            resp = await self.client.get(path, params=params, headers={"vmware-api-session-id": self._session or ""})
        resp.raise_for_status()
        return resp.json()

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        vm_name = target.vm or (target.host if not target.namespace else None)
        host_name = alert.labels.get("esxi_host") or alert.labels.get("host")
        try:
            if vm_name:
                for vm in await self._get("/api/vcenter/vm", {"names": vm_name}):
                    state = vm.get("power_state")
                    if state and state != "POWERED_ON":
                        ctx.findings.append(Finding(source=self.name, kind="vm_powered_off", weight=0.9,
                                                    detail=f"VM {vm.get('name')} is {state}",
                                                    data={"vm": vm.get("vm")}))
                    else:
                        ctx.events.append(f"vCenter: VM {vm.get('name')} {state}, {vm.get('cpu_count')} vCPU, "
                                          f"{vm.get('memory_size_MiB')} MiB")
            params = {"names": host_name} if host_name else None
            for h in await self._get("/api/vcenter/host", params):
                conn, power = h.get("connection_state"), h.get("power_state")
                if conn and conn != "CONNECTED":
                    ctx.findings.append(Finding(source=self.name, kind="host_disconnected", weight=0.9,
                                                detail=f"ESXi host {h.get('name')} is {conn} (power {power})",
                                                data={"host": h.get("name")}))
                elif power and power != "POWERED_ON":
                    ctx.findings.append(Finding(source=self.name, kind="host_disconnected", weight=0.9,
                                                detail=f"ESXi host {h.get('name')} power state {power}",
                                                data={"host": h.get("name")}))
            for ds in await self._get("/api/vcenter/datastore"):
                cap, free = ds.get("capacity") or 0, ds.get("free_space") or 0
                if cap and (used := 1 - free / cap) >= self.cfg.datastore_used_threshold:
                    ctx.findings.append(Finding(source=self.name, kind="disk_full", weight=0.8,
                                                detail=f"datastore {ds.get('name')} {used:.0%} used "
                                                       f"({free / 2**30:.0f} GiB free)",
                                                data={"datastore": ds.get("name")}))
        except (httpx.HTTPError, ValueError) as exc:
            ctx.errors.append(f"vmware: {exc}")
