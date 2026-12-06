"""The LoRA helpers that run without a GPU: dataset split and the eval gate."""

from __future__ import annotations

import json
import subprocess
import sys

from scripts.train.gate import decide

ROW = {"ok": True}


def results(acc: float, oks: dict[str, bool], harm: list[str] | None = None) -> dict:
    return {"summary": {"category_accuracy": acc, "runbook_accuracy": acc, "harm_cases": harm or []},
            "results": [{"name": n, "ok": ok} for n, ok in oks.items()]}


def test_gate_adopts_only_a_better_model():
    base = results(0.75, {"a": True, "b": True, "c": False, "d": True})
    better = results(1.0, {"a": True, "b": True, "c": True, "d": True})
    trade = results(0.75, {"a": True, "b": False, "c": True, "d": True})
    assert decide(base, better)[0]
    ok, reasons = decide(base, trade)
    assert not ok and "b" in reasons[-1]
    assert not decide(base, results(0.75, {"a": True, "b": True, "c": False, "d": True}, harm=["x"]))[0]


def test_split_keeps_every_example(tmp_path):
    lines, manifest = [], []
    for i in range(12):
        cat = "oom" if i < 8 else "config_error"
        lines.append(json.dumps({"messages": [{"role": "user", "content": f"case {i}"}]}))
        manifest.append(json.dumps({"incident_id": str(i), "category": cat}))
    (tmp_path / "train.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (tmp_path / "manifest.jsonl").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    out = subprocess.run([sys.executable, "scripts/train/split.py", str(tmp_path)], capture_output=True, text=True,
                         check=True).stdout
    train = (tmp_path / "train.jsonl").read_text(encoding="utf-8").splitlines()
    valid = (tmp_path / "valid.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(train) + len(valid) == 12 and len(valid) == 1 and "oom" in out
