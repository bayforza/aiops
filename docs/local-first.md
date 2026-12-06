# Local-first: making the local model good enough that the cloud is rarely needed

> Decision record: [adr/0003-local-first-learning-loop.md](adr/0003-local-first-learning-loop.md).
> Two goals, one project: learn how LLMs work by building each step, and drive the cloud usage rate
> towards zero without losing accuracy.

## The idea in one picture

```
                ┌──────────────────────────── learning loop ─────────────────────────────┐
                ▼                                                                         │
alert ─▶ rules + Drain3 ─▶ local model (+ RAG, few-shot, LoRA adapter) ─▶ evidence score ─┤
                                                                │                         │
                                                  uncertain?  ──┴─▶ cloud second opinion  │
                                                                         (rare, anonymised)│
                                                                                          │
                     operator rates the answer (correct / partial / wrong) ───────────────┘
                     confirmed answers ─▶ knowledge base (RAG) and training data (LoRA)
```

Every confirmed incident makes the local side stronger. The cloud is a teacher for the hard cases,
not a dependency. `cloud.enabled` stays false on live environments; the loop works without it.

## "Training" the local model: what it really means

Nobody here trains an LLM from scratch (that costs millions). There are cheaper ways to teach a
model about *your* infrastructure, and they are tried **cheapest first**. A step is kept only if the eval
shows a measurable gain and no new harm (the rule in ROADMAP.md).

| Step | Method | What you learn | Where in the code | Status |
|---|---|---|---|---|
| L0 | Rules and log templating before any model | Why LLMs need clean input; tokens cost time on CPU | `preprocess/` (Drain3, signals), `pipeline.strong_rule` | Done |
| L1 | Prompt, context budget, structured output | Tokens, context window, temperature, constrained decoding | `llm.py` (`SYSTEM_PROMPT`, `answer_schema`), `context.budget_chars`, `llm.temperature` | Done |
| L2 | Choose the model and the quantization | Parameters vs speed, GGUF Q4_K_M vs Q8, KV cache | `llm` + `local_llms` chain, `make eval` per model | Next |
| L3 | RAG: the organisation's memory | Embeddings, chunking, vector and hybrid search, reranking | `knowledge.py`, `vectors.py` (sqlite or pgvector); feeds `confidence.assess(similar_incidents=, past_success_rate=)` | Done |
| L4 | Dynamic few-shot from verified incidents, and answers from memory | In-context learning; when not to call a model at all | `pipeline._analyse` (examples in the prompt), `pipeline._from_memory`, `verify.py` (ADR 0005) | Done |
| L5 | LoRA fine-tuning on verified answers (distillation) | Fine-tuning, LoRA/QLoRA, adapters, GGUF conversion | `export-training-data` (`training.py`), `scripts/train/` (mlx-lm, Unsloth, `gate.py`) | Done; needs a few hundred verified incidents |
| L6 | Measure the loop | Eval discipline, cost and latency | `stats.py` cloud usage rate and accuracy per model; `cloud.min_local_confidence` | Partly done |

### L2: the right model on the right hardware

- Run `make eval` with `qwen2.5:3b-instruct`, `qwen2.5:7b-instruct` and one llama or gemma. Write accuracy,
  p50/p95 latency and RAM down in a table. That table is also the sizing answer for customers.
- Then try the same model at two quantizations (for example Q4_K_M and Q8_0 in llama.cpp). Quality usually
  drops less than speed rises; the eval tells you where it stops being true for *these* incidents.
- `local_llms` already chains models: a small fast one first, a bigger one when it fails or times out.

### L3: RAG, the biggest lever

A general model does not know that `payments-api` always fails when Redis in `cache-prod` is full. Your
past incidents do. RAG puts the relevant ones in the prompt.

1. **What to index:** confirmed incidents (alert, signals, root cause, fix, operator comment), runbooks,
   and later postmortems. Each incident is one chunk; runbooks are chunked per step.
2. **Embeddings, locally:** an embedding model through the same Ollama server
   (`bge-m3` is multilingual and handles Turkish; `nomic-embed-text` is lighter). No data leaves the host.
3. **Store:** pgvector in PostgreSQL (one database customers already know how to run and back up). SQLite
   with `sqlite-vec` is enough for the lab.
4. **Search:** hybrid. Filter on exact fields first (namespace, workload, alert name), then vector
   similarity, then keep the top 3. Exact matches matter more than fuzzy ones in operations.
5. **Use:** the retrieved incidents go into the prompt as "similar past incidents", and their count and fix
   success rate feed `confidence.assess`, which already accepts both.

### L4: few-shot, training without training

The same retrieval returns confirmed incident/answer pairs. Two or three of them in the prompt as worked
examples ("this context → this JSON answer") often lift a 3B-7B model more than a bigger model would. It
costs only prompt tokens, so watch `context.budget_chars` and latency on CPU.

### L5: LoRA, when the eval says so

Fine-tuning is worth it once RAG and few-shot have plateaued **and** there are enough confirmed examples
(a few hundred, spread over the categories). Until then it mostly memorises a small dataset.

```bash
# 1. Dataset from operator-confirmed incidents (stays on the machine)
make train-data                     # = aiops-copilot export-training-data
#    → out/<env>/training/train.jsonl  (chat format: system, user, assistant)
#    → out/<env>/training/manifest.jsonl (what went in, for review)

# 2. Train a LoRA adapter on the Mac (Apple Silicon, MLX). A 3B model is comfortable on 16 GB,
#    a 4-bit 7B model fits with a small batch.
pip install mlx-lm
mlx_lm.lora --model Qwen/Qwen2.5-3B-Instruct --train --data out/mac/training \
            --iters 600 --batch-size 2 --adapter-path out/mac/adapter
#    (mlx-lm wants train.jsonl and valid.jsonl in that folder: hold back ~10% as valid.jsonl)

# 3. Fuse, convert to GGUF, serve with Ollama
mlx_lm.fuse --model Qwen/Qwen2.5-3B-Instruct --adapter-path out/mac/adapter --save-path out/mac/fused
#    llama.cpp convert_hf_to_gguf.py out/mac/fused → quantize to Q4_K_M → Ollama Modelfile → ollama create

# 4. Add it as the first entry of local_llms and run make eval. Keep it only if it beats the base model.
```

On a server with one GPU, Unsloth (QLoRA) does the same in minutes. Training needs a GPU or Apple Silicon
once; **serving the result stays on CPU**, so the product promise does not change.

**Where the labels come from:**

- An answer the operator rated *correct* is the label, whoever produced it (rules, local model or cloud).
- Answers produced by a cloud model are excluded by default (`--include-cloud` to add them). Check the
  provider's terms first: some forbid using outputs to train other models. Operator-confirmed answers from
  the rules or the local model are always safe.
- *Wrong* and *partial* ratings never become training labels. They are the best new eval fixtures.

**Product angle:** one adapter per customer, trained on their incidents on their hardware. "The model learns
your infrastructure, and neither the data nor the model ever leaves your data centre."

### L6: proving it works

The number to show a customer and yourself is the **cloud usage rate** over time, next to root cause
accuracy. The loop is working when, month over month, the cloud rate falls and accuracy holds or rises.
`cloud.min_local_confidence` sets how often the cloud is asked; raise the local quality, not this threshold.

## Learning order

1. L1 again with a real model: `make setup && make up && make eval` on the Mac. Read the prompt in `llm.py`
   while the eval runs and change one thing at a time (temperature, context budget, language).
2. L2: the three-model table. You will feel what parameters and quantization mean.
3. L3 + L4: build RAG. This is where most of the quality comes from, and the core of "how LLMs use
   knowledge".
4. L5: once the store holds a few hundred confirmed incidents, the first LoRA adapter.
