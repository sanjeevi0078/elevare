#!/usr/bin/env python3
"""Mixed-precision merge of an mlx_lm DoRA adapter into its 4-bit base model.

Per adapted layer: mlx_lm's own DoRALinear.fuse(dequantize=True) gives the exact merged weight
(the same math `mlx_lm.fuse --dequantize` uses), which is then quantized to 8-bit. Every other
tensor stays exactly as it is in the 4-bit base. Layers are merged one at a time, so no ~9 GB
full-precision copy of the model is ever built in memory or written to disk.

Audit for each adapted matrix (Frobenius norms; W0 = dequantized 4-bit base, W = merged weight):
  delta_rel_to_base = |W - W0| / |W0|
  errB_over_delta   = |dequant(quantB(W)) - W| / |W - W0|    for B = 8 and B = 4

This is how the benchmarked `elevare-slm-4b` checkpoints were built (see docs/EVAL_BENCHMARKS.md):

    python scripts/merge_mixed.py <adapter_dir> <out_dir> [--base mlx-community/Qwen3-4B-Instruct-2507-4bit]
    mlx_lm.server --model <out_dir> --port 8080

<adapter_dir> holds mlx_lm.lora's adapters.safetensors + adapter_config.json. The base must already be in the
local HF cache, or be a local directory. Requires Apple silicon and `pip install "mlx-lm>=0.32.2"`; mlx is
deliberately not in requirements.txt. Peak memory is ~3.7 GB for Qwen3-4B. Re-merging the same adapter onto
the same base snapshot reproduces model.safetensors byte for byte.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import statistics
from pathlib import Path

import mlx.core as mx
from mlx import nn
from mlx.utils import tree_unflatten
from mlx_lm.tuner.dora import DoRALinear
from mlx_lm.utils import hf_repo_to_path, load, save

DEFAULT_BASE = "mlx-community/Qwen3-4B-Instruct-2507-4bit"
GROUP, HI_BITS = 64, 8


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fro(x: mx.array) -> float:
    return mx.sqrt(mx.sum(x.astype(mx.float32) ** 2)).item()


def qdq(w: mx.array, bits: int) -> mx.array:
    return mx.dequantize(*mx.quantize(w, group_size=GROUP, bits=bits), group_size=GROUP, bits=bits)


def _base_dir(base: str) -> Path:
    local = Path(base).expanduser()
    return local.resolve() if local.is_dir() else Path(hf_repo_to_path(base)).resolve()


def merge(adapter_dir: Path, out_dir: Path, base: str = DEFAULT_BASE) -> dict:
    model, tokenizer, config = load(base, adapter_path=str(adapter_dir), return_config=True)
    base_bits = config["quantization"]["bits"]
    assert config["quantization"]["group_size"] == GROUP and base_bits == 4, config["quantization"]

    dora = [(n, m) for n, m in model.named_modules() if isinstance(m, DoRALinear)]
    if not dora:
        raise SystemExit(f"no DoRA layers found: is {adapter_dir} a fine_tune_type=dora adapter?")
    replaced, per_matrix = [], []
    for name, mod in dora:
        assert mod.linear.bits == base_bits and mod.linear.group_size == GROUP, name
        w0 = mod._dequantized_weight()
        fused = mod.fuse(dequantize=True)  # exact merged weight, unquantized
        w = fused.weight
        dn = fro(w - w0)
        per_matrix.append({
            "matrix": name,
            "delta_rel_to_base": round(dn / fro(w0), 4),
            "err8_over_delta": round(fro(qdq(w, 8) - w) / dn, 4),
            "err4_over_delta": round(fro(qdq(w, 4) - w) / dn, 4),
        })
        q = nn.QuantizedLinear.from_linear(fused, group_size=GROUP, bits=HI_BITS)
        mx.eval(q.parameters())
        replaced.append((name, q))
        config["quantization"][name] = {"group_size": GROUP, "bits": HI_BITS}
        del w0, fused, w

    model.update_modules(tree_unflatten(replaced))
    assert not any(isinstance(m, DoRALinear) for _, m in model.named_modules())
    config.pop("quantization_config", None)  # save_config rewrites it from "quantization"

    base_path = _base_dir(base)
    base_cfg = json.loads((base_path / "config.json").read_text())
    # load() widens eos_token_id with the tokenizer's ids; keep the base's value so only weights differ from Stock.
    config["eos_token_id"] = base_cfg["eos_token_id"]

    out_dir.mkdir(parents=True, exist_ok=True)
    save(out_dir, str(base_path), model, tokenizer, config)
    # Tokenizer / template files: byte-for-byte copies of the base snapshot, not re-serialized ones.
    for f in out_dir.iterdir():
        if f.name not in ("config.json", "README.md") and not f.name.startswith("model"):
            f.unlink()
    for f in base_path.iterdir():
        if f.name not in ("config.json", "README.md") and not f.name.startswith("model"):
            shutil.copyfile(f.resolve(), out_dir / f.name)

    def med(k: str) -> float:
        return round(statistics.median(m[k] for m in per_matrix), 4)

    def mxv(k: str) -> float:
        return round(max(m[k] for m in per_matrix), 4)

    prov = {
        "method": "mixed-precision merge: exact merge of the DoRA adapter (mlx_lm DoRALinear.fuse(dequantize=True), "
                  "layer by layer); adapted matrices quantized to 8-bit, all other tensors copied verbatim from the "
                  "4-bit base",
        "base_model": base,
        "base_snapshot": base_path.name,
        "base_bits": base_bits,
        "group_size": GROUP,
        "adapter": adapter_dir.name,
        "adapter_sha256": sha256(adapter_dir / "adapters.safetensors"),
        "adapted_matrices": len(per_matrix),
        "audit_median": {k: med(k) for k in ("err8_over_delta", "err4_over_delta", "delta_rel_to_base")},
        "audit_max": {k: mxv(k) for k in ("err8_over_delta", "err4_over_delta")},
        "why": "re-quantizing the merged weights to 4-bit adds rounding noise ~half the size of the adapter's own "
               "weight change; 8-bit keeps it to ~3%",
        "per_matrix": per_matrix,
    }
    (out_dir / "quantization_provenance.json").write_text(json.dumps(prov, indent=2) + "\n")
    return prov


def main() -> None:
    p = argparse.ArgumentParser(description="Mixed-precision (8-bit adapted / 4-bit rest) merge of a DoRA adapter.")
    p.add_argument("adapter_dir", type=Path, help="mlx_lm.lora adapter dir (adapters.safetensors + adapter_config.json)")
    p.add_argument("out_dir", type=Path, help="where to write the merged model")
    p.add_argument("--base", default=DEFAULT_BASE, help="4-bit base: HF repo id in the local cache, or a local dir")
    args = p.parse_args()
    prov = merge(args.adapter_dir.expanduser().resolve(), args.out_dir.expanduser().resolve(), args.base)
    print(json.dumps({k: v for k, v in prov.items() if k != "per_matrix"}, indent=2))
    print(f"peak_memory_gb={mx.get_peak_memory() / 1e9:.2f}")


if __name__ == "__main__":
    main()
