"""Extension points for third-party engines (see docs/adr/0001-hybrid-engines.md).

Two kinds of pluggable engines feed the decision layer (rules, evidence score, routing, policy gate,
runbooks, PR, audit):

- ``SignalProvider`` turns collected context into ``Signal`` facts. Our rules are one; k8sgpt's
  analyzers are next. Signals are cheap, deterministic and read-only.
- ``Investigator`` is a deep, usually agentic, investigation engine such as HolmesGPT. It is called
  only as an escalation: when rules, the local models and the optional cloud second opinion still
  leave the incident uncertain. It answers in the same schema as the models.

Single-shot model clients (local chain, cloud second opinion) stay in llm.py. Whatever any engine
says, ``pipeline.merge_results``, the evidence score and the policy gate decide what happens.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..models import Alert, IncidentContext, Signal, Target
from ..runbooks import Runbook

# The common answer (also the JSON schema the models are held to, see llm.answer_schema):
# {"category": str, "root_cause": str, "confidence": float, "evidence": [str], "runbook_id": str | None}
Answer = dict[str, Any]


@dataclass
class InvestigationRequest:
    alert: Alert
    target: Target
    context: IncidentContext
    signals: list[Signal]
    candidates: list[Runbook]
    context_text: str = ""
    reference: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class SignalProvider(Protocol):
    name: str

    async def signals(self, alert: Alert, target: Target, ctx: IncidentContext, reference: datetime) -> list[Signal]:
        """Return facts found for this incident. Must be read-only and should be fast."""


class Investigator(Protocol):
    name: str
    model: str
    # "local": the engine and its model run inside the organisation.
    # "cloud": data may leave it; never used for local-only namespaces or classifications.
    kind: str

    async def investigate(self, req: InvestigationRequest) -> tuple[Answer, dict[str, Any]]:
        """Return (answer in the common schema, usage). Raise on failure."""


def merge_signals(groups: list[list[Signal]]) -> list[Signal]:
    """One signal per kind across providers, keeping the strongest; strongest first."""
    best: dict[str, Signal] = {}
    for group in groups:
        for s in group:
            cur = best.get(s.kind)
            if cur is None or s.weight > cur.weight:
                best[s.kind] = s
    return sorted(best.values(), key=lambda x: -x.weight)
