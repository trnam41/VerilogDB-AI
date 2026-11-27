"""Compare greedy first attempts with the adapter disabled and enabled on held-out widths."""
import argparse
import json
from pathlib import Path
import re
import sys

from build_corpus import HERE, OPS, bench

sys.path.insert(0, str(HERE.parent / "agent"))
from local_api import checkpoint_path, serve
from model_flow import INSTRUCTION, extract_rtl, make_prompt, retrieve, simulate, write_json


CASES = [("sat_add", 7, "comb"), ("gray", 13, "enabled"), ("rol", 23, "reg"),
         ("onehot", 40, "comb"), ("diff", 7, "enabled"), ("parity", 13, "reg")]


def evaluate(adapter, out, rag):
    out.mkdir(parents=True, exist_ok=True)
    rows = [json.loads(line) for line in (HERE / "data/test.jsonl").read_text(encoding="utf-8").splitlines()]
    cases = {(row["family"], row["width"], row["mode"]): row for row in rows}
    oracles = {name: oracle for name, _, _, oracle in OPS}
    results = {}
    with serve(checkpoint_path(), 18, out, adapter) as generate:
        for key in CASES:
            row = cases[key]
            label = row["top"]
            prompt = row["prompt"].replace(label, "unit")
            if rag:
                examples = retrieve(prompt, "unit", 2, synchronous_reset=row["mode"] != "comb")
                prompt = make_prompt(prompt, "unit", examples)
            tb = bench(row, oracles[row["family"]]).replace(label, "unit")
            tb = tb.replace("FAIL unit", "SPEC2RTL_FAIL unit").replace("OK unit", "SPEC2RTL_PASS")
            results[label] = {}
            for variant, scale in [("base", 0.0), ("adapter", 1.0)]:
                folder = out / label / variant
                folder.mkdir(parents=True, exist_ok=True)
                reply = ""
                try:
                    reply, _ = generate(prompt, INSTRUCTION, adapter_scale=scale)
                    rtl = extract_rtl(reply, "unit")
                    (folder / "unit.v").write_text(rtl, encoding="utf-8")
                    (folder / "tb.v").write_text(tb, encoding="ascii")
                    status, log = simulate(folder, "unit.v", "tb.v", "tb_unit")
                except ValueError as exc:
                    status, log = "failed", str(exc) + "\n" + reply
                if status == "unavailable":
                    raise RuntimeError(log)
                if re.search(r"warning: Port .* expects \d+ bits?, got \d+", log):
                    status = "failed"
                (folder / "result.txt").write_text(log, encoding="utf-8")
                results[label][variant] = status
                print(label, variant, status, flush=True)
    write_json(out / "summary.json", results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--adapter", type=Path, default=HERE / "artifacts/rtl-output-lora.gguf")
    parser.add_argument("--rag", action="store_true", help="Retrieve RTL examples as in design mode")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    out = args.out or HERE / "artifacts" / ("generation-rag" if args.rag else "generation")
    evaluate(args.adapter, out, args.rag)
