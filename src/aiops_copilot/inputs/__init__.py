"""Alert inputs: many tools in, one Alert model out (docs/inputs.md, docs/adr/0007-integrations.md)."""

from __future__ import annotations

import hmac
import json
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any

from ..config import InputConfig, Settings
from ..models import Alert, utcnow
from .base import LOOP_LABEL, SOURCE_KIND_LABEL, SOURCE_LABEL, InputError, normalize_severity
from .poll import build_poller, wanted
from .push import PUSH_ADAPTERS

log = logging.getLogger("aiops.inputs")

MAX_BODY = 1024 * 1024  # one webhook request; larger bodies are refused

__all__ = ["InputError", "InputHub", "MAX_BODY", "SOURCE_LABEL", "SOURCE_KIND_LABEL", "LOOP_LABEL"]


class InputHub:
    """Holds the configured inputs: push adapters by name, and pollers. Tags every alert with its source."""

    def __init__(self, inputs: list[InputConfig]):
        self.configs = {c.name: c for c in inputs}
        self.push: dict[str, Any] = {}
        self.pollers: list[Any] = []
        self.state: dict[str, dict[str, Any]] = {}
        for cfg in inputs:
            self.state[cfg.name] = {"kind": cfg.kind, "mode": "poll" if cfg.kind == "email" else cfg.mode,
                                    "received": 0, "last_ok": None, "last_error": None}
            try:
                if cfg.kind == "email" or cfg.mode == "poll":
                    self.pollers.append(build_poller(cfg))
                else:
                    self.push[cfg.name] = PUSH_ADAPTERS[cfg.kind](cfg)
            except Exception as exc:  # noqa: BLE001 - one broken input must not stop the others
                log.error("input %s disabled: %s", cfg.name, exc)
                self.state[cfg.name]["last_error"] = f"disabled: {exc}"

    @classmethod
    def from_settings(cls, s: Settings) -> InputHub:
        return cls(s.effective_inputs())

    # --- push ---------------------------------------------------------------------------------------

    def _check_token(self, cfg: InputConfig, headers: Mapping[str, str], query: Mapping[str, str],
                     fallback: Callable[[str | None], bool] | None) -> None:
        header = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
        if cfg.token_env:
            expected = os.environ.get(cfg.token_env, "")
            given = (header or "").removeprefix("Bearer ").strip() or query.get("token", "")
            if not expected or not hmac.compare_digest(given, expected):
                raise InputError(401, "invalid webhook token")
        elif fallback is not None and not fallback(header):
            raise InputError(401, "invalid webhook token")

    async def receive(self, name: str, raw: bytes, headers: Mapping[str, str], query: Mapping[str, str],
                      fallback_auth: Callable[[str | None], bool] | None = None) -> list[Alert] | dict[str, Any]:
        """The alerts in one webhook request, or a handshake answer (SNS subscription) to send back."""
        adapter = self.push.get(name)
        if adapter is None:
            raise InputError(404, f"no webhook input named {name!r}")
        cfg = adapter.cfg
        if len(raw) > MAX_BODY:
            raise InputError(413, "payload too large")
        self._check_token(cfg, headers, query, fallback_auth)
        adapter.verify(raw, headers)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError as exc:
            self.state[name]["last_error"] = "body is not JSON"
            raise InputError(400, "body is not JSON") from exc
        handshake = getattr(adapter, "handshake", None)
        if handshake is not None:
            answer = await handshake(payload, headers)
            if answer is not None:
                return answer
        try:
            alerts = adapter.parse(payload, headers)
        except InputError as exc:
            self.state[name]["last_error"] = str(exc)
            raise
        return self.tag(cfg, alerts)

    # --- shared -------------------------------------------------------------------------------------

    def tag(self, cfg: InputConfig, alerts: list[Alert]) -> list[Alert]:
        """Source labels, loop protection, filters; updates the per-input counters shown in the UI."""
        out = []
        for a in alerts:
            if LOOP_LABEL in a.labels:
                continue  # our own notification came back through a tool that is also an input
            labels = {**a.labels, SOURCE_LABEL: cfg.name, SOURCE_KIND_LABEL: cfg.kind}
            if "severity" in labels:
                labels["severity"] = normalize_severity(labels["severity"], cfg.severity_map) or labels["severity"]
            fp = a.fingerprint
            if fp and cfg.kind != "alertmanager" and not fp.startswith(f"{cfg.name}:") and ":" not in fp:
                fp = f"{cfg.name}:{fp}"
            alert = a.model_copy(update={"labels": labels, "fingerprint": fp})
            if wanted(alert, cfg):
                out.append(alert)
        st = self.state[cfg.name]
        st["received"] += len(out)
        st["last_ok"] = utcnow().isoformat()
        st["last_error"] = None
        return out

    def summary(self) -> list[dict[str, Any]]:
        return [{"name": n, "path": f"/webhook/{n}" if n in self.push else None, **st}
                for n, st in self.state.items()]
