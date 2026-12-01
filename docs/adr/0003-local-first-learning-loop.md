# ADR 0003: Local-first learning loop, fine-tuning last

- **Status:** Accepted, 2026-12-01
- **Decider:** Bayram Karagöz

## Context

The product promise is that data stays inside the organisation and no cloud AI fee is needed. Today the
local model is a general instruct model; when it is unsure, an optional cloud model gives a second opinion.
To keep the promise in practice, the local side has to get better with use, so the cloud is asked less and
less. The project is also the owner's way of learning how LLMs work, so each step should be one that can be
built and measured on its own.

## Decision

1. Improve the local model with a ladder of methods, **cheapest first**: rules and preprocessing, prompt and
   structured output, model and quantization choice, RAG over confirmed incidents and runbooks, dynamic
   few-shot, and only then LoRA fine-tuning. Details: [docs/local-first.md](../local-first.md).
2. **Operator ratings are the ground truth.** Only incidents whose latest root-cause rating is *correct*
   become knowledge base entries with full weight and training examples. Model confidence is never a label.
3. **Cloud outputs are excluded from training data by default** (`--include-cloud` to opt in after checking
   the provider's terms). The cloud stays an optional teacher for hard cases, never a requirement.
4. Training data, embeddings and adapters stay on the customer's hardware. Training may use a GPU or Apple
   Silicon once; serving stays on CPU.
5. Every step passes the existing eval gate: measurable gain, no new harm. The headline metric is the cloud
   usage rate over time next to root cause accuracy.

## Consequences

- `aiops-copilot export-training-data` (`training.py`) is the first piece: confirmed incidents → JSONL chat
  dataset, with the prompt rebuilt exactly as the pipeline sends it.
- RAG (README week 3b) moves ahead of fine-tuning: it needs far fewer examples and helps from the first
  confirmed incident.
- Per-customer adapters become a product feature, and also a versioning duty: an adapter is tied to a base
  model and a prompt version, and must be re-evaluated when either changes.
- Wrong and partial ratings feed the eval fixtures, not the training set.
