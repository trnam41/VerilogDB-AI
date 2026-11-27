"""
Module: flywheel.py
Mô tả: Vòng lặp tự học khép kín (Data Flywheel) cho hệ thống AI VerilogDB.
1. Tự động thu hoạch các thiết kế đã vượt qua Mô phỏng + Linter + Quartus từ `model_runs/`
   để làm giàu ngược lại cơ sở tri thức `VerilogDB` (`hardware_db.json`).
2. Tự động trích xuất các cặp `(rejected_rtl, feedback_log -> chosen_rtl)` theo chuẩn VeriPrefer
   lưu vào `training/data/preference_repairs.jsonl` phục vụ huấn luyện DPO / Repair SFT.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re

from verilog_linter import VerilogLinter

ROOT = Path(__file__).resolve().parents[1]
KB_PATH = ROOT / "knowledge_base" / "hardware_db.json"
FLYWHEEL_LOG = ROOT / "knowledge_base" / "flywheel_verified.jsonl"
REPAIR_PAIRS = ROOT / "training" / "data" / "preference_repairs.jsonl"


def canonical_rtl_hash(code: str, mod_name: str) -> str:
    clean = VerilogLinter.strip_comments(code)
    norm = re.sub(r"\bmodule\s+" + re.escape(mod_name) + r"\b", "module MOD", clean, count=1)
    norm = re.sub(r"\s+", " ", norm).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def record_verified_run(run_dir: Path, summary: dict, contract: dict | None = None, ingest_kb: bool = True) -> dict:
    """Record a passing run into the flywheel log and optionally merge unique designs into hardware_db.json."""
    out_info = {"recorded": False, "ingested_to_kb": False, "repair_pairs": 0}
    run_dir = Path(run_dir)
    if summary.get("status") != "passed":
        return out_info

    top = summary.get("top")
    if not top:
        return out_info

    attempts = summary.get("attempts") or []
    passed_attempt = next((a for a in reversed(attempts) if a.get("status") == "passed"), None)
    if not passed_attempt:
        return out_info

    att_idx = passed_attempt.get("attempt", len(attempts))
    rtl_path = run_dir / f"attempt-{att_idx}" / f"{top}.v"
    if not rtl_path.is_file():
        q_rtl = run_dir / "quartus" / f"{top}.v"
        rtl_path = q_rtl if q_rtl.is_file() else rtl_path
    if not rtl_path.is_file():
        return out_info

    chosen_rtl = rtl_path.read_text(encoding="utf-8", errors="replace")
    lint = VerilogLinter.lint_check(chosen_rtl, contract=contract)
    if not lint["valid"]:
        return out_info

    req_file = run_dir / "request.txt"
    spec_text = req_file.read_text(encoding="utf-8", errors="replace").strip() if req_file.is_file() else ""
    if not spec_text and contract:
        spec_text = contract.get("behavior", "")
    if not spec_text:
        return out_info

    sha = canonical_rtl_hash(chosen_rtl, top)
    _, parsed_ports = VerilogLinter.parse_module_ports(chosen_rtl)
    is_seq = bool(re.search(r"\b(?:posedge|negedge)\b", VerilogLinter.strip_comments(chosen_rtl)))

    entry = {
        "id": f"flywheel_{run_dir.name}",
        "name": top,
        "module_name": top,
        "source": "Spec2RTL Flywheel Verified",
        "category": "Sequential" if is_seq else "Combinational Logic",
        "spec": spec_text,
        "spec_vi": spec_text,
        "ports": [
            {"name": p["name"], "direction": p["direction"], "width": p["width"]}
            for p in parsed_ports
        ],
        "has_parameters": any(p.get("has_param") for p in parsed_ports),
        "is_sequential": is_seq,
        "clock_edge": (contract or {}).get("clock", {}).get("edge") if (contract or {}).get("clock") else None,
        "reset_type": "sync_high" if (contract or {}).get("synchronous_reset") else "none",
        "iverilog_verified": True,
        "quartus_verified": summary.get("quartus") == "compiled",
        "ppa": summary.get("ppa") or {},
        "timing": summary.get("timing") or {},
        "code_sha256": sha,
        "golden_rtl": chosen_rtl,
        "golden_tb": (run_dir / "testbench.v").read_text(encoding="utf-8", errors="replace")
        if (run_dir / "testbench.v").is_file()
        else "",
        "keywords": [top, "flywheel", "sequential" if is_seq else "combinational"],
    }

    FLYWHEEL_LOG.parent.mkdir(parents=True, exist_ok=True)
    existing_hashes = set()
    if FLYWHEEL_LOG.is_file():
        for line in FLYWHEEL_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    existing_hashes.add(json.loads(line).get("code_sha256"))
                except Exception:
                    pass
    if sha not in existing_hashes:
        with FLYWHEEL_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        out_info["recorded"] = True

    if ingest_kb and KB_PATH.is_file():
        try:
            kb = json.loads(KB_PATH.read_text(encoding="utf-8", errors="replace"))
            kb_hashes = {x.get("code_sha256") for x in kb if x.get("code_sha256")}
            if sha not in kb_hashes:
                kb.append(entry)
                KB_PATH.write_text(json.dumps(kb, ensure_ascii=False, indent=2), encoding="utf-8")
                out_info["ingested_to_kb"] = True
        except Exception:
            pass

    # Harvest VeriPrefer-style (rejected -> chosen) pairs when earlier attempts failed
    failed_attempts = [a for a in attempts if a.get("attempt", 0) < att_idx and a.get("status") != "passed"]
    if failed_attempts:
        REPAIR_PAIRS.parent.mkdir(parents=True, exist_ok=True)
        seen_pairs = set()
        if REPAIR_PAIRS.is_file():
            for line in REPAIR_PAIRS.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    try:
                        d = json.loads(line)
                        seen_pairs.add((d.get("run"), d.get("failed_attempt")))
                    except Exception:
                        pass
        with REPAIR_PAIRS.open("a", encoding="utf-8") as pf:
            for fa in failed_attempts:
                f_idx = fa.get("attempt")
                if (run_dir.name, f_idx) in seen_pairs:
                    continue
                f_dir = run_dir / f"attempt-{f_idx}"
                resp_file = f_dir / "response.txt"
                vlog_file = f_dir / "verification.log"
                if not resp_file.is_file():
                    continue
                pair_row = {
                    "run": run_dir.name,
                    "top": top,
                    "failed_attempt": f_idx,
                    "failed_status": fa.get("status"),
                    "spec": spec_text,
                    "rejected": resp_file.read_text(encoding="utf-8", errors="replace"),
                    "feedback": vlog_file.read_text(encoding="utf-8", errors="replace")[-2000:] if vlog_file.is_file() else "",
                    "chosen": chosen_rtl,
                }
                pf.write(json.dumps(pair_row, ensure_ascii=False) + "\n")
                out_info["repair_pairs"] += 1

    return out_info


def harvest_all_runs(runs_root: Path | None = None) -> dict:
    runs_root = runs_root or (ROOT / "model_runs")
    totals = {"scanned": 0, "recorded": 0, "ingested_to_kb": 0, "repair_pairs": 0}
    if not runs_root.is_dir():
        return totals
    for s_path in sorted(runs_root.glob("*/summary.json")):
        totals["scanned"] += 1
        try:
            summary = json.loads(s_path.read_text(encoding="utf-8", errors="replace"))
            c_path = s_path.parent / "contract.json"
            contract = json.loads(c_path.read_text(encoding="utf-8", errors="replace")) if c_path.is_file() else None
            res = record_verified_run(s_path.parent, summary, contract=contract, ingest_kb=True)
            totals["recorded"] += int(res["recorded"])
            totals["ingested_to_kb"] += int(res["ingested_to_kb"])
            totals["repair_pairs"] += res["repair_pairs"]
        except Exception:
            pass
    return totals


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Harvest verified RTL runs and repair pairs into VerilogDB.")
    p.add_argument("action", nargs="?", default="harvest", choices=["harvest"])
    print(json.dumps(harvest_all_runs(), indent=2, ensure_ascii=False))
