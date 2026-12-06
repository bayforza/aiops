#!/usr/bin/env bash
# LoRA on Apple silicon with mlx-lm, then a GGUF for Ollama/llama.cpp.
#   scripts/train/train_mlx.sh <data-folder> <hf-base-model> [iterations]
# Needs: pip install mlx-lm; llama.cpp checked out at $LLAMA_CPP (for the GGUF conversion).
set -euo pipefail
data="${1:?data folder with train.jsonl and valid.jsonl}"
base="${2:-Qwen/Qwen2.5-3B-Instruct}"
iters="${3:-600}"
out="out/lora"
mkdir -p "$out"

python -m mlx_lm lora --model "$base" --train --data "$data" --iters "$iters" \
  --batch-size 2 --num-layers 16 --learning-rate 1e-4 --mask-prompt --max-seq-length 4096 \
  --adapter-path "$out/adapter"
python -m mlx_lm fuse --model "$base" --adapter-path "$out/adapter" --save-path "$out/fused" --dequantize

: "${LLAMA_CPP:?set LLAMA_CPP to a llama.cpp checkout for convert_hf_to_gguf.py}"
python "$LLAMA_CPP/convert_hf_to_gguf.py" "$out/fused" --outfile "$out/model-f16.gguf" --outtype f16
"$LLAMA_CPP/build/bin/llama-quantize" "$out/model-f16.gguf" "$out/model-Q4_K_M.gguf" Q4_K_M
sed "s#__GGUF__#./model-Q4_K_M.gguf#" scripts/train/Modelfile.template > "$out/Modelfile"
echo "next: cd $out && ollama create aiops-lora -f Modelfile, then evaluate with scripts/train/gate.py"
