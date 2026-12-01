from __future__ import annotations

import asyncio
import json

from aiops_copilot.audit import AuditLog
from aiops_copilot.collectors import FixtureCollector
from aiops_copilot.models import Alert, IncidentContext
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.store import Store
from aiops_copilot.training import export_dataset
from eval.run_eval import load_fixtures


def _incident(settings, runbooks, name: str):
    c = next(c for c in load_fixtures() if c["name"] == name)
    ctx = IncidentContext.model_validate(c.get("context") or {})
    pipe = Pipeline(settings, [FixtureCollector(ctx, c.get("workload"))], runbooks, llms=[],
                    audit=AuditLog(settings.audit_path))
    return asyncio.run(pipe.run(Alert.model_validate(c["alert"])))


def test_export_only_confirmed_local_answers(settings, runbooks, tmp_path):
    store = Store(":memory:")
    oom = _incident(settings, runbooks, "oom-checkout-cache")
    pull = _incident(settings, runbooks, "image-pull-typo")
    disk = _incident(settings, runbooks, "disk-full-logs")
    cloud = disk.model_copy(deep=True, update={"id": "cloud-answered"})
    cloud.analysis.answered_by = {"name": "cloud", "model": "x", "kind": "cloud"}
    for inc in (oom, pull, disk, cloud):
        store.save_incident(inc)
    store.add_feedback(oom.id, "correct", "correct")
    store.add_feedback(pull.id, "wrong", None)
    store.add_feedback(cloud.id, "correct", None)
    # disk is not rated

    rep = export_dataset(store, runbooks, tmp_path)
    assert rep.written == 1 and rep.categories == {"oom": 1}
    assert rep.skipped["not rated"] == 1 and rep.skipped["rated wrong"] == 1
    assert any(k.startswith("cloud answer") for k in rep.skipped)

    row = json.loads((tmp_path / "train.jsonl").read_text(encoding="utf-8").splitlines()[0])
    roles = [m["role"] for m in row["messages"]]
    assert roles == ["system", "user", "assistant"]
    answer = json.loads(row["messages"][2]["content"])
    assert answer["category"] == "oom" and answer["runbook_id"] == "oom-increase-memory"
    assert "Candidate runbooks" in row["messages"][1]["content"]
    meta = json.loads((tmp_path / "manifest.jsonl").read_text(encoding="utf-8"))
    assert meta["incident_id"] == oom.id and meta["label_source"] == "rules"

    rep2 = export_dataset(store, runbooks, tmp_path, include_cloud=True)
    assert rep2.written == 2 and rep2.label_sources["cloud"] == 1
