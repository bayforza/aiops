# LoRA training for the local model

Teach the local model your incidents. The training data is what the copilot learned from: incidents whose fix
passed the 24-hour verification, or whose root cause an operator rated "correct" (`training.py`). Nothing
leaves the machine.

```
make train-data                                   # out/<env>/training/train.jsonl + manifest.jsonl
python scripts/train/split.py out/mac/training    # train.jsonl -> train/valid.jsonl (90/10, by category)

# Mac (Apple silicon), mlx-lm:
scripts/train/train_mlx.sh out/mac/training Qwen/Qwen2.5-3B-Instruct

# Linux with an NVIDIA GPU, Unsloth (QLoRA):
python scripts/train/train_unsloth.py --data out/mac/training --base unsloth/Qwen2.5-7B-Instruct --out out/lora

# Register the result in Ollama, evaluate it against the base model, keep it only if it is better:
ollama create aiops-qwen2.5-3b-lora -f out/lora/Modelfile
AIOPS_LLM_MODEL=qwen2.5:3b-instruct       make eval
AIOPS_LLM_MODEL=aiops-qwen2.5-3b-lora     make eval
python scripts/train/gate.py out/eval/results-qwen2.5_3b-instruct.json out/eval/results-aiops-qwen2.5-3b-lora.json
```

`gate.py` exits non-zero when the adapter is less accurate than the base model or gets a case wrong that the
base model got right in a category where a strong rule decided (harm). Only then add it to `local_llms`
(first in the list) or change `llm.model`. Rules for a useful dataset:

- A few hundred examples spread over the categories; below that, RAG and few-shot (already on) do better.
- `assistant_only_loss`/`--mask-prompt`: train on the answer, not on the prompt.
- Keep `max_length` above the longest example (`split.py` prints it) or examples are cut silently.
- Cloud answers are left out of the dataset unless `--include-cloud`; check the provider's terms first.
