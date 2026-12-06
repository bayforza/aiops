"""Split train.jsonl into train/valid.jsonl, stratified by category (from manifest.jsonl)."""

from __future__ import annotations

import json
import random
import sys
from collections import defaultdict
from pathlib import Path


def main(folder: str, valid_share: float = 0.1, seed: int = 7) -> int:
    d = Path(folder)
    examples = (d / "train.jsonl").read_text(encoding="utf-8").splitlines()
    manifest = [json.loads(x) for x in (d / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    if len(examples) != len(manifest):
        print("train.jsonl and manifest.jsonl differ in length; export again", file=sys.stderr)
        return 1
    by_cat: dict[str, list[str]] = defaultdict(list)
    for ex, m in zip(examples, manifest, strict=True):
        by_cat[m["category"]].append(ex)
    rng = random.Random(seed)
    train, valid = [], []
    for cat, items in sorted(by_cat.items()):
        rng.shuffle(items)
        n_valid = max(1, round(len(items) * valid_share)) if len(items) >= 5 else 0
        valid += items[:n_valid]
        train += items[n_valid:]
        print(f"{cat}: {len(items) - n_valid} train, {n_valid} valid")
    if not valid:
        valid = train[-1:]
    (d / "train.jsonl").write_text("\n".join(train) + "\n", encoding="utf-8")
    (d / "valid.jsonl").write_text("\n".join(valid) + "\n", encoding="utf-8")
    longest = max(len(x) for x in train + valid) // 4
    print(f"total {len(train)} train, {len(valid)} valid; longest example ~{longest} tokens (set max_length above)")
    if len(train) < 200:
        print("fewer than 200 examples: expect little gain over RAG + few-shot")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:2]))
