"""Our deterministic rules as a SignalProvider."""

from __future__ import annotations

from datetime import datetime

from ..models import Alert, IncidentContext, Signal, Target
from ..preprocess import detect_signals


class RuleSignalProvider:
    name = "rules"

    def __init__(self, window_minutes: int = 30):
        self.window_minutes = window_minutes

    async def signals(self, alert: Alert, target: Target, ctx: IncidentContext, reference: datetime) -> list[Signal]:
        return detect_signals(ctx, reference, self.window_minutes)
