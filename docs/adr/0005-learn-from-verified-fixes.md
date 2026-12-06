# ADR 0005: Group alerts first, answer verified problems from memory, verify every fix for 24 hours

- **Status:** Accepted, 2026-12-06
- **Decider:** Bayram Karagöz

## Context

The product promise is a copilot that needs the cloud as little as possible and, over time, the local model
as little as possible too. Until now every alert went through rules and the local model, and the only learning
signal was an operator's rating. Two problems follow:

- **Alert storms.** A failing node or database produces tens of alerts within minutes. Each one was analysed
  (one CPU model call each, one notification each). Operators drown and the queue grows.
- **No proof that a fix worked.** A rating says the operator agreed with the root cause, not that the proposed
  fix solved the problem. Without that proof the copilot cannot safely skip the model for a known problem.

Metehan Topalhan's local DevOps agent labels a fix "worked" when the problem does not come back for 24 hours
after the merge and trains on that label. Commercial products (Komodor Klaudia Memory, PagerDuty's SRE agent)
learn from past incidents too, but in the cloud.

## Decision

1. **Correlation before analysis** (`correlate.py`). An alert joins an open group when it has the same group
   key (first full label set of `correlation.group_by`: namespace + workload, vm, host, service, ...) or the
   same topology label (node, host, esxi_host, datastore) within `correlation.window_minutes`. More than
   `storm_threshold` new groups in the window become one storm group. Only a new group is analysed and
   notified; joined alerts are recorded with the incident. A group (and its incident) resolves when all its
   alerts resolved, so Alertmanager must send resolved notifications.
2. **Signature and memory** (`knowledge.py`). An incident's signature is built only from what is known before
   any model runs: alert name, target, signal kinds, finding kinds and normalised error log templates. Outcomes
   are counted per signature: `worked` / `failed` (verification) and `confirmed` / `rejected` (ratings). After
   `knowledge.min_verified` successes at `knowledge.min_success_rate` the copilot answers from memory: no local
   model, no cloud, no deep investigation. A strong rule always wins over memory. A later failure lowers the
   rate and the problem goes back to the models by itself.
3. **RAG and few-shot** (`vectors.py`). Each memory entry is embedded (feature hashing by default, any
   OpenAI-compatible embedding endpoint such as Ollama `bge-m3` optionally). Similar verified incidents go into
   the prompt as examples and into the evidence score. A near match above `knowledge.reuse_similarity` that is
   itself trusted is reused like an exact one. Storage: SQLite in one pod, pgvector for larger installations.
4. **Post-action verification** (`verify.py`). The window opens when an operator marks the fix applied or the
   copilot's pull request is merged. Within `verification.window_hours` (24) a new group with the same key is a
   failure; at the end, the alert must be resolved (`require_resolved`). The verdict is written to memory, to
   the audit log, and makes the incident a LoRA training example (`training.py`, label `verified`).

## Consequences

- (+) One storm, one analysis, one notification. The UI shows the noise removed.
- (+) Known problems are answered in milliseconds with no model; the "answered without a model" rate is a
  product KPI next to cloud usage.
- (+) The training set is labelled by outcomes, not by the model's own confidence.
- (-) A wrong grouping hides a second, unrelated problem inside a group for up to the window length. The group
  page lists every joined alert and why it joined; `group_by` and `topology_labels` are configurable.
- (-) Memory is only as good as the signature. Numbers and pod suffixes are normalised away; a changed log
  format creates a new signature and the problem goes through the models again until it is verified.
- (-) Verification needs resolved notifications and a stable group key. Without them every fix "fails" at the
  end of the window (safe direction: nothing is reused).
