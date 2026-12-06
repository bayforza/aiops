"""Eval gate: keep a fine-tuned model only if it beats the base model on the recorded incidents.

    python scripts/train/gate.py <base results.json> <candidate results.json>

Both files come from `make eval` (out/eval/results-<model>.json). Exit code 0 = adopt, 1 = reject.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def decide(base: dict, cand: dict) -> tuple[bool, list[str]]:
    b, c = base["summary"], cand["summary"]
    reasons = [f"category accuracy {b['category_accuracy']:.0%} -> {c['category_accuracy']:.0%}",
               f"runbook accuracy {b.get('runbook_accuracy', 0):.0%} -> {c.get('runbook_accuracy', 0):.0%}"]
    ok = (c["category_accuracy"] >= b["category_accuracy"]
          and c.get("runbook_accuracy", 0) >= b.get("runbook_accuracy", 0))
    base_right = {r["name"] for r in base["results"] if r.get("ok")}
    regressions = [r["name"] for r in cand["results"] if r["name"] in base_right and not r.get("ok")]
    if regressions:
        ok = False
        reasons.append("now wrong where the base model was right: " + ", ".join(regressions))
    if len(c.get("harm_cases", [])) > len(b.get("harm_cases", [])):
        ok = False
        reasons.append(f"more harm cases: {c['harm_cases']}")
    return ok, reasons


def main(argv: list[str]) -> int:
    ok, reasons = decide(load(argv[0]), load(argv[1]))
    print("\n".join(reasons))
    print("ADOPT" if ok else "REJECT")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
