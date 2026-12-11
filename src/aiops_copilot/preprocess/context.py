"""Render the collected context as compact text within a character budget.

Every line holds text written by applications or people, so each goes through the prompt injection guard."""

from __future__ import annotations

from ..models import Alert, IncidentContext, Signal, Target
from .guard import WITHHELD, clean, suspicious


def _section(title: str, lines: list[str]) -> str:
    return f"## {title}\n" + "\n".join(lines) if lines else ""


def render_context(alert: Alert, target: Target, ctx: IncidentContext, signals: list[Signal],
                   budget_chars: int = 6000) -> str:
    # Sections in priority order; later ones are trimmed first when over budget.
    sections: list[tuple[str, list[str]]] = [
        ("Alert", [
            f"name={alert.name} severity={alert.labels.get('severity', '?')}",
            f"namespace={target.namespace} workload={target.workload} pod={target.pod}"
            + (f" host={target.host}" if target.host else "") + (f" vm={target.vm}" if target.vm else "")
            + (f" database={target.database}" if target.database else ""),
            f"summary={alert.annotations.get('summary') or alert.annotations.get('description', '')}"[:400],
        ]),
        ("Detected signals", [f"- [{s.kind} w={s.weight}] {s.detail}" for s in signals]),
        ("Containers", [
            f"- {c.name} image={c.image} ready={c.ready} restarts={c.restart_count} "
            f"waiting={c.waiting_reason} last_terminated={c.last_terminated_reason} "
            f"exit={c.last_exit_code} mem_limit={c.memory_limit}"
            for c in ctx.containers
        ]),
        ("Infrastructure, database and network findings", [
            f"- [{f.source}] {f.kind}: {f.detail}" for f in ctx.findings
        ]),
        ("Traces (error spans)", [
            f"- [{t.source}] {t.service} {t.operation}: {t.error_spans}/{t.total} with errors"
            + (f", fails in {t.downstream}" if t.downstream else "") + (f", p95 {t.p95_ms:.0f} ms" if t.p95_ms else "")
            + (f": {t.sample}" if t.sample else "")
            for t in ctx.traces
        ]),
        ("Recent changes", [f"- {c.at.isoformat() if c.at else '?'} {c.description}" for c in ctx.changes]),
        ("Kubernetes events", [f"- {e}" for e in ctx.events[-15:]]),
        ("Metrics (last/min/max)", [
            f"- {m.name}: last={m.last:.3g} min={m.min:.3g} max={m.max:.3g} {m.unit}"
            for m in ctx.metrics if m.last is not None
        ]),
        ("Log templates (count, error?, sample)", [
            f"- x{t.count}{' ERROR' if t.is_error else ''}: {t.sample}" for t in ctx.log_templates
        ]),
    ]
    out: list[str] = []
    used = 0
    for title, lines in sections:
        kept: list[str] = []
        for raw in lines:
            line = f"- {WITHHELD}" if suspicious(raw) else clean(raw)
            if used + len(line) + 1 > budget_chars:
                break
            kept.append(line)
            used += len(line) + 1
        block = _section(title, kept)
        if block:
            out.append(block)
    return "\n\n".join(out)
