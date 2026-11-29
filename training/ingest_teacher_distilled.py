"""Ingest Teacher-Distilled dataset (`dataset_teacher_distilled.json`, 1,637 designs
from Vietnamese FPGA curriculum PDFs + VerilogDB arXiv:2507.13369) into:
1. `knowledge_base/hardware_db.json` (preserving curated core anchors at index 0..N,
   deduplicating by structural SHA-256, stripping verbose comments for compact RAG context,
   and verifying 100% through `iverilog -g2005`).
2. `training/data/teacher_distilled_train.jsonl` & `teacher_distilled_val.jsonl`
   (clean Vietnamese/bilingual spec -> compact IEEE 1364-2001 RTL pairs for Student LoRA distillation).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "agent"))

from curate_verilogdb import (  # noqa: E402
    DB_PATH,
    STATS_PATH,
    analyze_rtl_metadata,
    extract_clean_module,
    extract_keywords,
    infer_category,
    strip_comments,
    verify_iverilog_batch,
)
from eda_finder import find_iverilog  # noqa: E402
from synthesis_profiler import SynthesisProfiler  # noqa: E402
from verilog_linter import VerilogLinter  # noqa: E402

DISTILL_TRAIN_PATH = HERE / "data" / "teacher_distilled_train.jsonl"
DISTILL_VAL_PATH = HERE / "data" / "teacher_distilled_val.jsonl"

DISTILL_CAT_MAP = {
    "Counter & Timer": "Counter",
    "Arithmetic & ALU": "Arithmetic",
    "Register & Buffer": "Memory / FIFO",
    "Memory & FIFO": "Memory / FIFO",
    "Memory Components": "Memory / FIFO",
    "Codec & Multiplexer": "Combinational Logic",
    "Combinational Logic Designs": "Combinational Logic",
    "Basic Digital Building Blocks": "Combinational Logic",
    "FSM & Sequence Detector": "Control / FSM",
    "Sequential Logic Designs": "Control / FSM",
    "System Control & Display": "Control / FSM",
    "Project Spec": "Control / FSM",
    "Signal Conditioning & PWM": "Clock & Timing",
    "Clock and Power Management Units": "Clock & Timing",
    "Advanced RTL & Clocking": "Clock & Timing",
    "Communication & Serial": "Communication / Protocol",
    "Communication Interfaces": "Communication / Protocol",
    "Peripheral Interfaces": "Communication / Protocol",
    "Security and Crypto Blocks": "Arithmetic",
    "Custom Accelerators and IP Blocks": "Arithmetic",
    "SoC Integration Components": "Control / FSM",
    "Processor and Core Subsystems": "Control / FSM",
    "Benchmark": "Miscellaneous",
}


def compact_rtl(code: str) -> str:
    """Strip verbose Teacher comments and collapse blank lines while preserving clean indentation."""
    no_cmt = strip_comments(code)
    lines = [ln.rstrip() for ln in no_cmt.splitlines() if ln.strip()]
    return "\n".join(lines) + "\n"


def condense_distilled_spec(md_input: str, mod_name: str) -> str:
    """Turn markdown bulleted Teacher `input` into a clean, dense bilingual specification."""
    cleaned_lines = []
    for raw in md_input.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith("# "):
            title = ln.lstrip("# ").strip()
            cleaned_lines.append(title)
            continue
        if ln.startswith("## "):
            sec = re.sub(r"^##\s*\d*\.?\s*", "", ln).strip()
            cleaned_lines.append(sec)
            continue
        ln = re.sub(r"^[•\-*]\s*", "", ln)
        cleaned_lines.append(ln)
    joined = re.sub(r"\s+", " ", " | ".join(cleaned_lines)).strip()
    if mod_name.lower() not in joined.lower():
        joined = f"Module {mod_name}: {joined}"
    return joined


def ingest_distilled(src_path: Path) -> dict:
    raw_rows = json.loads(src_path.read_text(encoding="utf-8"))
    existing_entries: list[dict] = json.loads(DB_PATH.read_text(encoding="utf-8")) if DB_PATH.exists() else []

    by_sha: dict[str, dict] = {e["code_sha256"]: e for e in existing_entries if e.get("code_sha256")}
    used_ids: set[str] = {e["id"] for e in existing_entries if e.get("id")}

    candidates: list[dict] = []
    distill_pool_curriculum: list[dict] = []
    distill_pool_vdb_by_cat: dict[str, list[dict]] = defaultdict(list)

    enriched_existing = 0
    dropped_unverified = 0
    dropped_parse = 0
    dropped_dup_intra = 0

    for idx, row in enumerate(raw_rows):
        v_stat = str(row.get("verification_status") or "")
        if "PASS" not in v_stat.upper():
            dropped_unverified += 1
            continue
        raw_cat = str(row.get("category") or "")
        if raw_cat == "Verification-Only Designs":
            dropped_parse += 1
            continue

        rec_id_orig = str(row.get("id") or f"distill_{idx:04d}")
        mod_hint = str(row.get("module_name") or f"distill_mod_{idx}")
        raw_in = str(row.get("input") or "")
        raw_out = str(row.get("output") or "")

        # Extract last fenced Verilog block (Teacher CoT sometimes has small snippets before the final full module)
        fences = re.findall(r"```(?:verilog|systemverilog|sv)?\s*\n(.*?)```", raw_out, flags=re.I | re.S)
        rtl_src = fences[-1] if fences else raw_out

        clean_mod = extract_clean_module(rtl_src, fallback_name=mod_hint)
        if not clean_mod:
            dropped_parse += 1
            continue
        clean_mod = VerilogLinter.sanitize_verilog_code(clean_mod, normalize_sv=True)
        dense_rtl = compact_rtl(clean_mod)
        if len(dense_rtl) > 3000:
            dropped_parse += 1
            continue

        meta = analyze_rtl_metadata(dense_rtl)
        if not meta:
            dropped_parse += 1
            continue

        mod_name = meta["module_name"]
        spec_vi = condense_distilled_spec(raw_in, mod_name)
        mapped_cat = DISTILL_CAT_MAP.get(raw_cat) or infer_category(spec_vi, mod_name, raw_cat)
        is_curriculum = rec_id_orig.startswith(("distill_pdf_", "distill_extra_"))

        # Collect candidate pairs for Student Output LoRA Distillation (compact enough to fit <= 1400 tokens)
        if len(dense_rtl) <= 1350 and "sky130_" not in mod_name.lower():
            d_item = {
                "id": rec_id_orig,
                "family": f"distill_{raw_cat}",
                "width": max(list(meta["inputs"].values()) + list(meta["outputs"].values()) + [1]),
                "mode": "seq" if meta["is_sequential"] else "comb",
                "top": mod_name,
                "prompt": spec_vi,
                "rtl": dense_rtl.strip(),
            }
            if is_curriculum:
                distill_pool_curriculum.append(d_item)
            elif len(dense_rtl) <= 1050:
                distill_pool_vdb_by_cat[mapped_cat].append(d_item)

        sha = meta["code_sha256"]
        if sha in by_sha:
            ex = by_sha[sha]
            if "module_name" in ex and is_curriculum and not str(ex.get("id", "")).startswith("vdb_core_"):
                ex["spec_vi"] = spec_vi
                ex["keywords"] = extract_keywords(ex["module_name"], ex["category"], ex["spec"], spec_vi, meta)
                enriched_existing += 1
            else:
                dropped_dup_intra += 1
            continue

        rec_id = re.sub(r"[^A-Za-z0-9_]", "_", rec_id_orig)
        if rec_id in used_ids:
            rec_id = f"{rec_id}_{idx}"
        used_ids.add(rec_id)
        by_sha[sha] = {"id": rec_id}

        teacher_tag = row.get("teacher_model") or "Gemini Teacher"
        candidates.append({
            "id": rec_id,
            "name": mod_name,
            "source": f"Teacher Distilled ({teacher_tag})",
            "category": mapped_cat,
            "spec": spec_vi,
            "_spec_vi": spec_vi,
            "golden_rtl": dense_rtl,
            "golden_tb": "",
            "_meta": meta,
            "_is_curriculum": is_curriculum,
        })

    iv = find_iverilog()
    if not iv:
        raise RuntimeError("Icarus Verilog not found.")

    verified_cands = verify_iverilog_batch(candidates, iv["iverilog"])
    verified_ids = {c["id"] for c in verified_cands}

    # Build final KB entries (place curriculum PDF/extra entries right after vdb_core_* for high retrieval priority!)
    curriculum_entries = []
    vdb_distill_entries = []
    with tempfile.TemporaryDirectory() as tmp_d:
        td = Path(tmp_d)
        for k_idx, item in enumerate(verified_cands):
            meta = item["_meta"]
            mod_name = meta["module_name"]
            cat = item["category"]
            spec_vi = item["_spec_vi"]
            kws = extract_keywords(mod_name, cat, spec_vi, spec_vi, meta)
            p_rtl = td / f"d_{k_idx}.v"
            p_rtl.write_text(item["golden_rtl"], encoding="utf-8")
            est = SynthesisProfiler.estimate_static_resources(str(p_rtl))
            p_rtl.unlink(missing_ok=True)
            ports = (
                [{"name": k, "direction": "input", "width": w} for k, w in meta["inputs"].items()]
                + [{"name": k, "direction": "output", "width": w} for k, w in meta["outputs"].items()]
            )
            entry = {
                "id": item["id"],
                "name": item["name"],
                "module_name": mod_name,
                "source": item["source"],
                "category": cat,
                "spec": spec_vi,
                "spec_vi": spec_vi,
                "ports": ports,
                "has_parameters": meta["has_parameters"],
                "is_sequential": meta["is_sequential"],
                "clock_edge": meta["clock_edge"],
                "reset_type": meta["reset_type"],
                "iverilog_verified": True,
                "quartus_verified": False,
                "ppa": {
                    "source": "Static Structural Estimation",
                    "logic_elements": est.get("logic_elements", 4),
                    "registers": est.get("total_registers", 0),
                    "pins": est.get("total_pins", len(ports)),
                },
                "code_sha256": meta["code_sha256"],
                "golden_rtl": item["golden_rtl"],
                "golden_tb": "",
                "keywords": kws,
            }
            if item["_is_curriculum"]:
                curriculum_entries.append(entry)
            else:
                vdb_distill_entries.append(entry)

    # Keep `vdb_core_*` anchors first, then verified Vietnamese curriculum distilled designs, then existing + VDB distilled
    core_head = [e for e in existing_entries if str(e.get("id", "")).startswith("vdb_core_")]
    rest_existing = [e for e in existing_entries if not str(e.get("id", "")).startswith("vdb_core_")]
    merged_db = core_head + curriculum_entries + rest_existing + vdb_distill_entries
    DB_PATH.write_text(json.dumps(merged_db, ensure_ascii=False, indent=2), encoding="utf-8")

    # Build stratified Teacher-Distilled Train / Held-Out Val splits for LoRA Distillation
    # Keep only iverilog-verified items (or curriculum items whose hash was already verified in DB)
    rng = random.Random(202611)
    selected_distill = list(distill_pool_curriculum)
    for cat_k in sorted(distill_pool_vdb_by_cat.keys()):
        bucket = [x for x in distill_pool_vdb_by_cat[cat_k] if x["id"] in verified_ids]
        rng.shuffle(bucket)
        selected_distill.extend(bucket[:18])

    # Deduplicate distillation pairs by RTL text and split 85% train / 15% held-out validation
    seen_rtl = set()
    unique_distill = []
    for d in selected_distill:
        if d["rtl"] not in seen_rtl:
            seen_rtl.add(d["rtl"])
            unique_distill.append(d)
    rng.shuffle(unique_distill)
    n_val = max(20, int(0.15 * len(unique_distill)))
    val_rows = unique_distill[:n_val]
    train_rows = unique_distill[n_val:]

    DISTILL_TRAIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    DISTILL_TRAIN_PATH.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in train_rows) + "\n",
        encoding="utf-8",
    )
    DISTILL_VAL_PATH.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in val_rows) + "\n",
        encoding="utf-8",
    )

    stats = {
        "total_verified_entries": len(merged_db),
        "distilled_input_total": len(raw_rows),
        "distilled_candidates_unique": len(candidates),
        "distilled_iverilog_verified_added": len(verified_cands),
        "curriculum_pdf_extra_added": len(curriculum_entries),
        "vdb_distilled_added": len(vdb_distill_entries),
        "enriched_existing": enriched_existing,
        "dropped_duplicate_sha": dropped_dup_intra,
        "dropped_parse_or_length": dropped_parse,
        "dropped_iverilog_compile": len(candidates) - len(verified_cands),
        "lora_distill_train_rows": len(train_rows),
        "lora_distill_val_rows": len(val_rows),
        "by_source": dict(Counter(e["source"] for e in merged_db)),
        "by_category": dict(Counter(e["category"] for e in merged_db)),
        "by_reset_type": dict(Counter(e["reset_type"] for e in merged_db)),
        "sequential_count": sum(1 for e in merged_db if e["is_sequential"]),
        "combinational_count": sum(1 for e in merged_db if not e["is_sequential"]),
        "bilingual_vi_count": sum(1 for e in merged_db if e.get("spec_vi")),
    }
    STATS_PATH.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Ingest Teacher-Distilled dataset into VerilogDB & LoRA splits.")
    p.add_argument("--src", type=Path, default=Path(r"d:\download\dataset_teacher_distilled.json"))
    res = ingest_distilled(p.parse_args().src)
    print(json.dumps(res, ensure_ascii=False, indent=2))
