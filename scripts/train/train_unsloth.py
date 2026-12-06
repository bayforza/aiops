"""QLoRA with Unsloth on an NVIDIA GPU, exported as GGUF for Ollama / llama.cpp.

    pip install unsloth trl datasets
    python scripts/train/train_unsloth.py --data out/mac/training --base unsloth/Qwen2.5-7B-Instruct --out out/lora
"""

from __future__ import annotations

import argparse
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--base", default="unsloth/Qwen2.5-7B-Instruct")
    ap.add_argument("--out", default="out/lora")
    ap.add_argument("--epochs", type=float, default=2.0)
    ap.add_argument("--max-length", type=int, default=4096)
    ap.add_argument("--quant", default="q4_k_m")
    a = ap.parse_args()

    from datasets import load_dataset  # noqa: PLC0415 - heavy, optional
    from trl import SFTConfig, SFTTrainer  # noqa: PLC0415
    from unsloth import FastLanguageModel  # noqa: PLC0415

    model, tokenizer = FastLanguageModel.from_pretrained(a.base, max_seq_length=a.max_length, load_in_4bit=True)
    model = FastLanguageModel.get_peft_model(model, r=16, lora_alpha=16, lora_dropout=0.0,
                                             target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                                                             "gate_proj", "up_proj", "down_proj"])
    data = load_dataset("json", data_files={"train": str(Path(a.data) / "train.jsonl"),
                                            "validation": str(Path(a.data) / "valid.jsonl")})
    trainer = SFTTrainer(
        model=model, processing_class=tokenizer, train_dataset=data["train"], eval_dataset=data["validation"],
        args=SFTConfig(output_dir=a.out, num_train_epochs=a.epochs, per_device_train_batch_size=2,
                       gradient_accumulation_steps=4, learning_rate=1e-4, max_length=a.max_length,
                       assistant_only_loss=True, eval_strategy="epoch", logging_steps=10, report_to=[]),
    )
    trainer.train()
    out = Path(a.out)
    model.save_pretrained_gguf(str(out / "gguf"), tokenizer, quantization_method=a.quant)
    gguf = next((out / "gguf").glob("*.gguf"))
    template = (Path(__file__).parent / "Modelfile.template").read_text(encoding="utf-8")
    (out / "Modelfile").write_text(template.replace("__GGUF__", str(gguf.resolve())), encoding="utf-8")
    print(f"next: ollama create aiops-lora -f {out / 'Modelfile'}, then scripts/train/gate.py")


if __name__ == "__main__":
    main()
