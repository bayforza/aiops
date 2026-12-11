"""Rules against rules + k8sgpt on live faults in the kind lab (docs/k8sgpt.md).

    kubectl --context kind-aiops apply -f eval/lab/manifests.yaml    # then wait about two minutes
    python -m eval.lab.run -c environments/mac.yaml [--no-llm]
    kubectl --context kind-aiops delete namespace aiops-eval

Collects each incident once, then analyses the same context with both providers. Needs k8sgpt on the PATH.
Only talks to kind clusters.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import yaml

from aiops_copilot.collectors import FixtureCollector, Window
from aiops_copilot.collectors.kubernetes import KubernetesCollector
from aiops_copilot.config import load_settings
from aiops_copilot.llm import LLMClient
from aiops_copilot.models import Alert, IncidentContext, Target, utcnow
from aiops_copilot.pipeline import Pipeline
from aiops_copilot.providers import RuleSignalProvider
from aiops_copilot.providers.k8sgpt import K8sGPTSignalProvider
from aiops_copilot.runbooks import RunbookStore

NAMESPACE = "aiops-eval"
HERE = Path(__file__).parent


def logs(context: str, workload: str) -> list[str]:
    """Current and previous container logs (the lab's Loki may not be reachable from the workstation)."""
    lines: list[str] = []
    for extra in ([], ["--previous"]):
        out = subprocess.run(["kubectl", "--context", context, "-n", NAMESPACE, "logs", f"deploy/{workload}",
                              "--tail=50", *extra], capture_output=True, encoding="utf-8", timeout=20)
        if out.returncode == 0:
            lines += out.stdout.splitlines()
    return lines


async def collect(case: dict, alert: Alert, kube, context: str) -> IncidentContext:
    ctx = IncidentContext()
    target = Target(namespace=NAMESPACE, workload=case["workload"])
    now = utcnow()
    await kube.collect(alert, target, Window(start=now - timedelta(minutes=30), end=now), ctx)
    ctx.log_lines = logs(context, case["workload"])
    return ctx


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("-c", "--config", required=True)
    p.add_argument("--no-llm", action="store_true")
    args = p.parse_args()
    s = load_settings(args.config)
    context = s.kubernetes.context or ""
    if not context.startswith("kind-"):
        raise SystemExit(f"refusing: only kind clusters (context {context!r})")
    runbooks = RunbookStore.from_dir("runbooks")
    kube = KubernetesCollector(kubeconfig=s.kubernetes.kubeconfig, context=context)
    k8sgpt = K8sGPTSignalProvider(s.signals.k8sgpt, s.kubernetes)
    llm = None if args.no_llm else LLMClient(s.llm.base_url, s.llm.model)
    rows = []
    for case in yaml.safe_load((HERE / "cases.yaml").read_text(encoding="utf-8")):
        alert = Alert(labels={"alertname": case["alert"], "namespace": NAMESPACE, "deployment": case["workload"]},
                      startsAt=utcnow())
        ctx = await collect(case, alert, kube, context)
        row = {"workload": case["workload"], "expected": case["expected"]}
        for name, extra in (("rules", []), ("rules+k8sgpt", [k8sgpt])):
            t0 = time.perf_counter()
            inc = await Pipeline(s, [FixtureCollector(ctx.model_copy(deep=True), case["workload"])], runbooks,
                                 llm=llm, signal_providers=[RuleSignalProvider(s.context.window_minutes), *extra],
                                 ).run(alert)
            a = inc.analysis
            row[name] = {"got": a.category.value, "ok": a.category.value == case["expected"],
                         "confidence": a.confidence, "seconds": round(time.perf_counter() - t0, 1),
                         "k8sgpt": [f"{x.kind}: {x.detail}" for x in inc.signals if x.source == "k8sgpt"],
                         "errors": inc.context.errors}
        rows.append(row)
        print(f"{row['workload']:18} {row['expected']:14} " + "  ".join(
            f"{n}: {'OK' if row[n]['ok'] else 'XX'} {row[n]['got']:13} {row[n]['confidence']:.2f} "
            f"{row[n]['seconds']:5.1f}s" for n in ("rules", "rules+k8sgpt")), flush=True)
    out = Path("out/eval")
    out.mkdir(parents=True, exist_ok=True)
    name = "rules" if args.no_llm else s.llm.model.replace(":", "_")
    (out / f"lab-k8sgpt-{name}.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    for n in ("rules", "rules+k8sgpt"):
        print(f"{n}: {sum(r[n]['ok'] for r in rows)}/{len(rows)}")


if __name__ == "__main__":
    asyncio.run(main())
