# Engine roadmap: k8sgpt and HolmesGPT behind our decision layer

> Updated 2026-11-30. Decision record: [docs/adr/0001-hybrid-engines.md](docs/adr/0001-hybrid-engines.md).
> This plan runs next to the weekly product roadmap in the README.
> Rule: a feature is merged only if the eval shows a measurable gain and no new harm.
> Default autonomy is level 1: open PRs, never merge. Level 2+ (ADR 0007) runs approved actions through a
> delivery system (Argo CD, Flux, AWX, CI); the copilot itself never runs `kubectl apply/exec`.

## Architecture

```
Alertmanager ─▶ Collectors (K8s, Prometheus, Loki, Git)                  read-only
                    │
                    ▼
            Signal providers ── rules (ours)  +  k8sgpt analyzers (E2)
                    │
                    ▼
            Rule-based RCA (a strong signal is a fact)
                    │
                    ▼
            Local models ── single call, JSON schema, tried in order
                    │
                    ▼
            Evidence score + routing ── cloud second opinion, anonymised, optional
                    │
       still uncertain and no strong rule?
                    │ yes
                    ▼
            Deep investigation ── HolmesGPT (E3); a cloud engine never sees local-only data
                    │
                    ▼
            Merge + policy gate (strong rules always win)
                    │
                    ▼
            Approved runbook ─▶ code-generated patch ─▶ GitOps PR ─▶ human approval
                    │                       or approved action (Argo CD / Flux / AWX / CI, level 2+)
                    │
                    └─▶ hash-chained audit · notification · UI · ITSM
```

**Ours (the differentiation):** policy gate and graded autonomy, runbook selection and code-generated
patches, GitOps PRs, audit, evidence score, data residency routing, eval on customer incidents
(contribution and harm), operator feedback, air-gapped install, noise reduction, BDDK/KVKK/PCI evidence.

**Reused:** k8sgpt analyzers (signals), HolmesGPT toolsets and agent loop (deep investigation).
We do not write new collectors or our own agent for what these already cover.

## Phases

| Phase | Scope | Learning | Output |
|---|---|---|---|
| **E1** | **Engine core** (this release) | LLM basics, structured output, eval | `SignalProvider` and `Investigator` interfaces, escalation rule with data residency check, JSON schema output, contribution/harm eval, ADR |
| E2 | k8sgpt signal provider (provider done, docs/k8sgpt.md) | k8sgpt analyzers, MCP | `k8sgpt analyze -o json` → `Signal`; fixtures with recorded k8sgpt output; rules vs rules+k8sgpt eval |
| E3 | HolmesGPT escalation (adapter done, docs/holmesgpt.md) | Agent loops, tool use, LiteLLM | HolmesGPT HTTP adapter, read-only RBAC, answer mapped to our schema, three-engine comparison table |
| E4 | Security and observability | OWASP LLM Top 10, OTel GenAI | Prompt injection fixtures, log text marked as data, Langfuse/OTel traces per engine |
| E5 | Packaging (Helm chart with Ollama and pgvector done, ADR 0006) | vLLM, llama.cpp, quantization, GPU on K8s | One Helm chart (copilot + k8sgpt + HolmesGPT + llama.cpp/vLLM), offline images, model × hardware benchmark |
| E6 | Noise and pilot (alert grouping done, ADR 0005) | Anomaly detection, alert correlation | Alert grouping before analysis, POC kit (together with README weeks 3b and 4) |

### E1: Engine core

- [x] `SignalProvider` interface; our rules are `RuleSignalProvider`; signals carry `source`
- [x] `Investigator` interface and `pipeline._escalate`: runs only below `investigation.escalate_below` and
      without a strong rule; used only if better supported by the evidence; capped at the evidence score
- [x] Data residency: `routing.local_only_reason` blocks a `cloud` engine for local-only namespaces and
      classifications even when `cloud.enabled` is false
- [x] JSON schema output for local and OpenAI-compatible cloud models (`structured_output`), category and
      runbook as enums; `json_object` fallback
- [x] Eval: contribution, harm and a confusion matrix against the rules-only baseline
- [x] ADR 0001
- [x] json_schema verified with Ollama on qwen2.5 3b and 7b (every answer parsed); llama.cpp and vLLM still open
- [x] Fixtures grown from 12 to 30: 11 rule gaps, one case the rules get wrong, findings and traces
- [x] Category definitions in the prompt, with "prefer unknown over a guess" (measured below)
- [ ] Third model in the table (one llama or gemma)

Eval on 30 cases, Ollama on an M1 Pro (16 GB), `python -m eval.run_eval` (2026-12-08). Rules alone: 63.3%.

| Model | Prompt | Category | Runbook | Contribution | Harm | Median / max s |
|---|---|---|---|---|---|---|
| qwen2.5:3b-instruct | category names only | 70.0% | 66.7% | 5 | 3 | 3.5 / 6.4 |
| qwen2.5:3b-instruct | with definitions | 80.0% | 73.3% | 5 | 0 | 2.8 / 6.4 |
| qwen2.5:7b-instruct | category names only | 73.3% | 70.0% | 5 | 2 | 6.1 / 11.7 |
| qwen2.5:7b-instruct | with definitions | 83.3% | 76.7% | 7 | 1 | 5.1 / 13.8 |

Harm came from the "unknown" cases (latency or CPU only, a data validation error): the models guessed a
category. Still wrong for both: connection or DNS errors to a dependency read as `bad_deploy`, "too many
clients" read as `bad_deploy`, and a NetworkPolicy change read as `dependency` (the rules say that too).

### E2: k8sgpt signal provider

- [x] `providers/k8sgpt.py`: `k8sgpt analyze --namespace <ns> --filter Pod,Deployment,... -o json`, no `--explain`
      (docs/k8sgpt.md)
- [x] `results[].error[].Text` → `Signal(source="k8sgpt")`; known texts map to our signal kinds, the rest become
      one `k8sgpt_finding` signal for the model; only results about the alert's workload, pod or node
- [x] Recorded k8sgpt output in `tests/fixtures/k8sgpt-demo.json`; optional binary in the image
      (`--build-arg K8SGPT_VERSION`)
- [x] Eval on the lab (`eval/lab/`): of 11 faults, rules 7 → 8, 3b 7 → 8, 7b 6 → 9, none worse (docs/k8sgpt.md)
- Later: the same over `k8sgpt serve --mcp`

### E3: HolmesGPT escalation

- `providers/holmes.py`: send the alert and our compact context to the HolmesGPT server, map the reply to
  our schema
- HolmesGPT in its own service account with `get/list/watch` only
- `kind` follows HolmesGPT's model: `local` with a local model, `cloud` otherwise
- Comparison on the same cases: rules, rules+local, rules+local+HolmesGPT; accuracy, latency, tokens

### E4: security and observability

- [x] Prompt injection: attack fixtures (`eval/injection.yaml`), collected text marked as data, lines addressed to a
      model withheld, no automatic step on a flagged incident (docs/prompt-injection.md)
- [ ] OTel/Langfuse traces per engine

## Local-first learning loop (L0-L6)

> Plan and method: [docs/local-first.md](docs/local-first.md). Decision: [ADR 0003](docs/adr/0003-local-first-learning-loop.md).
> Goal: the local model improves with every confirmed incident, the cloud usage rate falls towards zero.

- [x] L0-L1: rules, Drain3, prompt, context budget, JSON schema output
- [x] L5 step 1: `export-training-data` / `make train-data`, operator-confirmed incidents → JSONL chat dataset
- [ ] L2: three-model eval table, then Q4_K_M vs Q8_0 for the best one (merges with E1 and E5)
- [x] L3: embeddings (hashing or Ollama `bge-m3`), sqlite in the lab, pgvector for production; similar verified
      incidents feed `similar_incidents` and `past_success_rate` (knowledge.py, vectors.py)
- [x] L4: top-k similar verified incidents as few-shot examples in the prompt
- [x] L4b: answer from memory without a model after verified successes; 24 h post-action verification (ADR 0005)
- [x] L5 step 2: `scripts/train/` for mlx-lm (Mac) and Unsloth (GPU), train/valid split, GGUF + Ollama
      Modelfile, eval gate against the base model (`gate.py`)
- [x] L6: cloud usage rate per month next to accuracy in the UI (Reports, "Cloud use per month")

## Learning path (tied to phases)

1. **LLM basics** (E1): tokens, context, sampling, structured output. Karpathy, "Intro to Large Language Models".
2. **Eval** (every phase): golden datasets, confusion matrix, variance, LLM-as-judge. promptfoo, Inspect, DeepEval.
3. **k8sgpt internals** (E2): analyzers, filters, anonymisation, MCP server.
4. **Agents and tool use** (E3): ReAct loop, toolset design, step and budget limits; learn by reading HolmesGPT.
5. **LLM security** (E4): OWASP LLM Top 10, prompt injection (logs are attacker-writable data), EU AI Act,
   KVKK, BDDK.
6. **LLMOps observability** (E4): OpenTelemetry GenAI semantic conventions, Langfuse or Arize Phoenix.
7. **Model serving** (E5): Ollama → llama.cpp → vLLM, GGUF/AWQ, KV cache, KServe, NVIDIA GPU Operator, OpenShift AI.
8. **Classic ML** (E6): STL, z-score/MAD, Isolation Forest, alert grouping, topology-based correlation.
9. **RAG** (README week 3b): embeddings, chunking, hybrid search, reranking; pgvector.
10. **Fine-tuning** (only if the eval says so): LoRA/QLoRA with Unsloth.
11. **Positioning** (E6): "the layer that makes HolmesGPT and k8sgpt safe to use in regulated, audited,
    air-gapped environments". Metrics: MTTR, noise reduction, correct runbook rate.
