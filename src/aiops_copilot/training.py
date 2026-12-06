"""Turn operator-confirmed incidents into a fine-tuning dataset for the local model.

This is the first step of the local-first learning loop (docs/local-first.md):

    incident -> answer (rules, local model or cloud) -> operator rating -> dataset -> LoRA -> better local model

Only confirmed incidents become training examples: the latest root-cause rating is "correct", or the fix
passed post-action verification (verify.py: applied, problem gone for the whole window). A "wrong" or
"partial" rating, or a failed verification, keeps an incident out. The label is the operator's or the
verification's, never the model's own confidence. The prompt is rebuilt exactly as the pipeline
sends it (render_context + build_messages), so the model is trained on the inputs it will see.

Answers that came from a cloud model are left out unless include_cloud is set. Check the provider's terms
before training on its outputs; an answer the operator confirmed and the rules or the local model produced
is always safe to use.

The output never leaves the machine: two JSONL files under the output directory.
- train.jsonl: {"messages": [system, user, assistant]} per line, the chat format mlx-lm, Unsloth and
  most LoRA tools read directly.
- manifest.jsonl: one line per example with incident id, category, runbook and label source, for review.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .llm import build_messages
from .models import Category, Incident
from .preprocess import render_context
from .runbooks import RunbookStore
from .store import Store


@dataclass
class ExportReport:
    written: int = 0
    skipped: Counter = field(default_factory=Counter)
    categories: Counter = field(default_factory=Counter)
    label_sources: Counter = field(default_factory=Counter)

    def summary(self) -> str:
        lines = [f"examples written: {self.written}"]
        if self.categories:
            lines.append("by category: " + ", ".join(f"{k}={v}" for k, v in sorted(self.categories.items())))
        if self.label_sources:
            lines.append("answer came from: " + ", ".join(f"{k}={v}" for k, v in sorted(self.label_sources.items())))
        if self.skipped:
            lines.append("skipped: " + ", ".join(f"{k}={v}" for k, v in sorted(self.skipped.items())))
        return "\n".join(lines)


def example_for(incident: Incident, runbooks: RunbookStore, budget_chars: int = 6000,
                language: str = "en") -> dict:
    """One chat example: the prompt the pipeline would send, and the confirmed answer as the reply."""
    candidates = runbooks.match(incident.signals, incident.alert)
    context_text = render_context(incident.alert, incident.target, incident.context, incident.signals, budget_chars)
    messages = build_messages(context_text, candidates, language)
    a = incident.analysis
    allowed = {rb.id for rb in candidates}
    answer = {
        "category": a.category.value,
        "root_cause": a.root_cause,
        "confidence": round(max(0.0, min(1.0, a.confidence)), 2),
        "evidence": a.evidence[:4],
        "runbook_id": a.runbook_id if a.runbook_id in allowed else None,
    }
    messages.append({"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)})
    return {"messages": messages}


def export_dataset(store: Store, runbooks: RunbookStore, out_dir: str | Path, *, include_cloud: bool = False,
                   budget_chars: int = 6000, language: str = "en") -> ExportReport:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    votes = store.latest_votes()
    report = ExportReport()
    with (out / "train.jsonl").open("w", encoding="utf-8") as train, \
            (out / "manifest.jsonl").open("w", encoding="utf-8") as manifest:
        for inc in store.incidents(limit=100_000):
            vote = votes.get(inc.id, {}).get("root_cause")
            verified = (inc.verification or {}).get("status")
            if verified == "failed" or vote in ("wrong", "partial"):
                report.skipped[f"rated {vote}" if vote in ("wrong", "partial") else "fix failed verification"] += 1
                continue
            if vote != "correct" and verified != "worked":
                report.skipped["not rated"] += 1
                continue
            if inc.analysis.category == Category.UNKNOWN or not inc.analysis.root_cause:
                report.skipped["no answer to learn from"] += 1
                continue
            source = inc.analysis.answered_by.get("kind", "rules")
            if source == "cloud" and not include_cloud:
                report.skipped["cloud answer (use --include-cloud after checking the provider terms)"] += 1
                continue
            train.write(json.dumps(example_for(inc, runbooks, budget_chars, language), ensure_ascii=False) + "\n")
            manifest.write(json.dumps({
                "incident_id": inc.id,
                "category": inc.analysis.category.value,
                "runbook_id": inc.analysis.runbook_id,
                "label_source": source,
                "label": "verified" if verified == "worked" else "rated",
                "answered_by": inc.analysis.answered_by.get("model", ""),
            }, ensure_ascii=False) + "\n")
            report.written += 1
            report.categories[inc.analysis.category.value] += 1
            report.label_sources[source] += 1
    return report
