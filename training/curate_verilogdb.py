"""Automated multi-source VerilogDB acquisition, SV-to-Verilog2001 normalization,
bilingual (VI/EN) hardware annotation, and Icarus/Quartus EDA verification gate.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "agent"))

from eda_finder import find_iverilog, find_quartus_map  # noqa: E402
from synthesis_profiler import SynthesisProfiler  # noqa: E402

KB_DIR = ROOT / "knowledge_base"
DB_PATH = KB_DIR / "hardware_db.json"
BACKUP_PATH = KB_DIR / "hardware_db_raw_backup.json"
STATS_PATH = KB_DIR / "verilogdb_stats.json"

HF_ROWS_URL = "https://datasets-server.huggingface.co/rows"

# Technical English -> Vietnamese hardware glossary for bilingual indexing
TECH_GLOSSARY = [
    (r"\bsynchronous\s+active[- ]high\s+reset\b", "reset đồng bộ tích cực mức cao"),
    (r"\bsynchronous\s+active[- ]low\s+reset\b", "reset đồng bộ tích cực mức thấp"),
    (r"\basynchronous\s+active[- ]high\s+reset\b", "reset bất đồng bộ tích cực mức cao"),
    (r"\basynchronous\s+active[- ]low\s+reset\b", "reset bất đồng bộ tích cực mức thấp"),
    (r"\bsynchronous\s+reset\b", "reset đồng bộ"),
    (r"\basynchronous\s+reset\b", "reset bất đồng bộ"),
    (r"\brising\s+edge\b|\bposedge\b", "cạnh lên xung nhịp"),
    (r"\bfalling\s+edge\b|\bnegedge\b", "cạnh xuống xung nhịp"),
    (r"\bfinite\s+state\s+machine\b|\bfsm\b", "máy trạng thái hữu hạn FSM"),
    (r"\bup[- /]down\s+counter\b", "bộ đếm lên xuống"),
    (r"\bgray\s+counter\b|\bgray\s+code\b", "mã Gray / bộ đếm Gray"),
    (r"\bjohnson\s+counter\b", "bộ đếm Johnson"),
    (r"\bring\s+counter\b", "bộ đếm vòng ring counter"),
    (r"\bdecade\s+counter\b|\bbcd\s+counter\b", "bộ đếm thập phân BCD"),
    (r"\bcounter\b", "bộ đếm"),
    (r"\bshift\s+register\b", "thanh ghi dịch"),
    (r"\bserial[- ]to[- ]parallel\b|\bsipo\b", "chuyển nối tiếp sang song song SIPO"),
    (r"\bparallel[- ]to[- ]serial\b|\bpiso\b", "chuyển song song sang nối tiếp PISO"),
    (r"\bbarrel\s+shifter\b", "bộ dịch vòng barrel shifter"),
    (r"\bfifo\b", "bộ đệm hàng đợi FIFO"),
    (r"\bdual[- ]port\s+ram\b", "bộ nhớ RAM hai cổng"),
    (r"\bsingle[- ]port\s+ram\b|\bram\b", "bộ nhớ RAM"),
    (r"\brom\b", "bộ nhớ chỉ đọc ROM"),
    (r"\buart\b", "giao tiếp nối tiếp UART"),
    (r"\bspi\b", "giao tiếp ngoại vi nối tiếp SPI"),
    (r"\bi2c\b", "giao tiếp I2C"),
    (r"\bpwm\b|\bpulse\s+width\s+modulation\b", "điều chế độ rộng xung PWM"),
    (r"\bdebounc\w*\b", "chống dội phím nhấn"),
    (r"\bedge\s+detect\w*\b", "phát hiện cạnh tín hiệu"),
    (r"\bpulse\s+detect\w*\b", "phát hiện xung"),
    (r"\bsequence\s+detect\w*\b", "phát hiện chuỗi bit"),
    (r"\bpriority\s+encoder\b", "bộ mã hóa ưu tiên"),
    (r"\bdecoder\b", "bộ giải mã"),
    (r"\bencoder\b", "bộ mã hóa"),
    (r"\bmultiplexer\b|\bmux\b", "bộ dồn kênh chọn ngõ vào MUX"),
    (r"\bdemultiplexer\b|\bdemux\b", "bộ phân kênh DEMUX"),
    (r"\barbiter\b", "bộ phân xử ưu tiên arbiter"),
    (r"\balu\b|\barithmetic\s+logic\s+unit\b", "khối số học và logic ALU"),
    (r"\badder\b", "bộ cộng"),
    (r"\bsubtractor\b", "bộ trừ"),
    (r"\bmultiplier\b", "bộ nhân"),
    (r"\bdivider\b|\bfrequency\s+divider\b", "bộ chia / chia tần số"),
    (r"\bcomparator\b", "bộ so sánh"),
    (r"\bparity\b", "kiểm tra chẵn lẻ parity"),
    (r"\bcrc\b", "kiểm tra dư chu trình CRC"),
    (r"\blfsr\b", "thanh ghi dịch hồi tiếp tuyến tính LFSR"),
    (r"\bpopcount\b|\bpopulation\s+count\b", "đếm số bit 1"),
    (r"\bone[- ]?hot\b", "mã one-hot"),
    (r"\bseven[- ]segment\b|\b7[- ]seg\w*\b", "giải mã LED 7 đoạn"),
    (r"\btwo'?s\s+complement\b", "bù hai có dấu"),
    (r"\bsaturat\w*\b", "bão hòa"),
    (r"\bcombinational\b", "mạch tổ hợp"),
    (r"\bsequential\b", "mạch tuần tự"),
]

CATEGORY_RULES = [
    ("Control / FSM", r"\bfsm\b|state\s+machine|sequence\s+detect|traffic|vending|elevator|lock|arbiter|handshake|mealy|moore"),
    ("Counter", r"\bcounter\b|count|modulo|ring_counter|johnson|dem_"),
    ("Clock & Timing", r"freq_div|frequency\s+div|clock\s+div|pwm|timer|debounc|edge\s+detect|pulse"),
    ("Memory / FIFO", r"\bfifo\b|\bram\b|\brom\b|shift\s+reg|sipo|piso|lfsr|buffer|register\s+file"),
    ("Communication / Protocol", r"\buart\b|\bspi\b|\bi2c\b|\baxi\b|serial|tx\b|rx\b|baud"),
    ("Arithmetic", r"\badd\w*\b|\bsub\w*\b|\bmul\w*\b|\bdiv\w*\b|\balu\b|compar|bcd|saturat|popcount|crc|parity"),
    ("Combinational Logic", r"\bmux\b|multiplex|decoder|encoder|shifter|onehot|gray|7seg|seven_seg|lut"),
]

CATEGORY_VI = {
    "Control / FSM": "Điều khiển & Máy trạng thái FSM",
    "Counter": "Bộ đếm tuần tự",
    "Clock & Timing": "Xung nhịp & Định thời",
    "Memory / FIFO": "Bộ nhớ, Thanh ghi dịch & FIFO",
    "Communication / Protocol": "Giao thức truyền thông nối tiếp",
    "Arithmetic": "Số học & Xử lý bit",
    "Combinational Logic": "Mạch tổ hợp & Giải mã",
    "Processor / CPU": "Vi xử lý & Đường dữ liệu",
    "Miscellaneous": "Mạch số tổng hợp",
}


def strip_comments(code: str) -> str:
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    code = re.sub(r"//[^\n]*", "", code)
    return code


def extract_clean_module(raw_code: str, fallback_name: str = "") -> str | None:
    if not raw_code or not isinstance(raw_code, str):
        return None
    fences = re.findall(r"```(?:verilog|systemverilog|sv)?\s*\n(.*?)```", raw_code, flags=re.I | re.S)
    text = (fences[0] if fences else raw_code).strip()
    # Keep only single-module designs so top-level compilation & RAG stay unambiguous
    no_comments = strip_comments(text)
    mods = list(re.finditer(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\b", no_comments))
    ends = list(re.finditer(r"\bendmodule\b", no_comments))
    if len(mods) != 1 or len(ends) != 1:
        return None
    m_match = re.search(r"\bmodule\s+[A-Za-z_][A-Za-z0-9_]*\b.*?\bendmodule\b", text, flags=re.S)
    if not m_match:
        return None
    code = m_match.group(0).strip()

    # Reject non-synthesizable / SV-only complex constructs
    clean = strip_comments(code)
    forbidden = (
        r"\b(?:interface|endinterface|class|endclass|package|endpackage|typedef|enum|struct|union|"
        r"always_latch|fork|join|chandle|string|real|realtime|event|assert|assume|cover|property|sequence)\b"
    )
    if re.search(forbidden, clean):
        return None
    # Reject simulation system tasks or compiler directives unsafe for synthesis
    if re.search(r"\$(?!(?:signed|unsigned|clog2)\b)\w+", clean):
        return None
    if re.search(r"`(?!(?:timescale|define|ifdef|ifndef|else|endif|default_nettype)\b)\w+", clean):
        return None
    if re.search(r"\binitial\b", clean):
        return None

    # Remove intra-assignment simulation delays like `q <= #1 d;` or `assign #2 y = a;`
    code = re.sub(r"(<=|=)\s*#\s*\d+(?:\.\d+)?\s*", r"\1 ", code)
    code = re.sub(r"\bassign\s+#\s*\d+(?:\.\d+)?\s+", "assign ", code)
    if re.search(r"#\s*\d+", strip_comments(code)):
        # Any remaining `#N` outside `#(parameter ...)` is a simulation delay
        without_params = re.sub(r"#\s*\([^)]*\)", "", strip_comments(code))
        if re.search(r"#\s*\d+", without_params):
            return None

    # Safe SystemVerilog -> Verilog-2001 normalization
    code = re.sub(r"\balways_comb\b", "always @(*)", code)
    code = re.sub(r"\balways_ff\s*@", "always @", code)

    if re.search(r"\blogic\b", strip_comments(code)):
        code = _convert_sv_logic_to_v2001(code)
        if re.search(r"\blogic\b", strip_comments(code)):
            return None

    # Rename generic placeholder module names (TopModule / RefModule) when a meaningful name exists
    if fallback_name:
        safe_fb = re.sub(r"[^A-Za-z0-9_]", "_", fallback_name).strip("_")
        if re.match(r"^[0-9]", safe_fb):
            safe_fb = "m_" + safe_fb
        cur_mod = re.search(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\b", strip_comments(code))
        if cur_mod and cur_mod.group(1) in {"RefModule", "TopModule", "top_module", "module_top"} and safe_fb:
            old = cur_mod.group(1)
            code = re.sub(r"\bmodule\s+" + re.escape(old) + r"\b", f"module {safe_fb}", code, count=1)

    return code.strip() + "\n"


def _convert_sv_logic_to_v2001(code: str) -> str:
    clean = strip_comments(code)
    # Identify identifiers assigned inside procedural always blocks
    proc_assigned = set()
    for blk in re.finditer(r"\balways\s*@[^;]+?\bbegin\b(.*?)\bend\b", clean, flags=re.S):
        body = blk.group(1)
        for lhs in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:<=|=)(?!=)", body):
            proc_assigned.add(lhs.group(1))
    for blk in re.finditer(r"\balways\s*@\s*\([^)]*\)\s*(?!begin\b)([^;]+;)", clean, flags=re.S):
        body = blk.group(1)
        for lhs in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:<=|=)(?!=)", body):
            proc_assigned.add(lhs.group(1))

    code = re.sub(r"\binput\s+logic\b", "input wire", code)
    code = re.sub(r"\binout\s+logic\b", "inout wire", code)

    def repl_output(m: re.Match) -> str:
        signed_vec = m.group(1) or ""
        name = m.group(2)
        kind = "reg" if name in proc_assigned else "wire"
        return f"output {kind} {signed_vec}{name}"

    code = re.sub(
        r"\boutput\s+logic\s*((?:signed\s*)?(?:\[[^\]]+\]\s*)?)([A-Za-z_][A-Za-z0-9_]*)\b",
        repl_output,
        code,
    )

    def repl_internal(m: re.Match) -> str:
        signed_vec = m.group(1) or ""
        name = m.group(2)
        kind = "reg" if name in proc_assigned else "wire"
        return f"{kind} {signed_vec}{name}"

    code = re.sub(
        r"(?<![A-Za-z0-9_])logic\s+((?:signed\s*)?(?:\[[^\]]+\]\s*)?)([A-Za-z_][A-Za-z0-9_]*)\b",
        repl_internal,
        code,
    )
    return code


def analyze_rtl_metadata(code: str) -> dict | None:
    clean = strip_comments(code)
    m = re.search(
        r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\s*(#\s*\([^;]*?\))?\s*\((.*?)\)\s*;",
        clean,
        flags=re.S,
    )
    if not m:
        return None
    mod_name, param_blk, port_blk = m.group(1), m.group(2), m.group(3)

    # Extract parameter defaults if any
    params = {}
    for pm in re.finditer(r"\bparameter\b(?:\s+\w+)?\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)", clean):
        params[pm.group(1)] = int(pm.group(2))

    def eval_width(msb_s: str | None, lsb_s: str | None) -> int:
        if msb_s is None or lsb_s is None:
            return 1
        expr_m, expr_l = msb_s.strip(), lsb_s.strip()
        for k, v in params.items():
            expr_m = re.sub(r"\b" + re.escape(k) + r"\b", str(v), expr_m)
            expr_l = re.sub(r"\b" + re.escape(k) + r"\b", str(v), expr_l)
        try:
            if re.fullmatch(r"[0-9+\-*/ ()]+", expr_m) and re.fullmatch(r"[0-9+\-*/ ()]+", expr_l):
                return max(1, abs(int(eval(expr_m)) - int(eval(expr_l))) + 1)
        except Exception:
            pass
        return 8

    inputs, outputs = {}, {}
    # Check ANSI style ports inside header first
    if re.search(r"\b(?:input|output)\b", port_blk):
        cur_dir = None
        cur_w = 1
        for tok in port_blk.split(","):
            tok = tok.strip()
            if not tok:
                continue
            dm = re.match(r"^(input|output|inout)\b(.*)$", tok, flags=re.S)
            if dm:
                cur_dir = dm.group(1)
                rest = dm.group(2)
                rest = re.sub(r"\b(?:wire|reg|signed|unsigned)\b", " ", rest)
                wm = re.search(r"\[\s*([^:\]]+)\s*:\s*([^\]]+)\s*\]", rest)
                cur_w = eval_width(wm.group(1), wm.group(2)) if wm else 1
                nm = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=.*)?$", rest.strip())
                if nm and cur_dir in ("input", "output"):
                    (inputs if cur_dir == "input" else outputs)[nm.group(1)] = cur_w
            elif cur_dir in ("input", "output"):
                nm = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=.*)?$", tok)
                if nm:
                    (inputs if cur_dir == "input" else outputs)[nm.group(1)] = cur_w
    else:
        # Verilog-1995 body port declarations
        body = clean[m.end():]
        for decl in re.finditer(
            r"\b(input|output)\b\s*(?:wire|reg|signed|unsigned|\s)*(\[\s*[^:\]]+\s*:\s*[^\]]+\s*\])?\s*([^;]+);",
            body,
        ):
            d_kind, rng, names_str = decl.group(1), decl.group(2), decl.group(3)
            wm = re.search(r"\[\s*([^:\]]+)\s*:\s*([^\]]+)\s*\]", rng) if rng else None
            w = eval_width(wm.group(1), wm.group(2)) if wm else 1
            for piece in names_str.split(","):
                nm = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)", piece)
                if nm:
                    (inputs if d_kind == "input" else outputs)[nm.group(1)] = w

    if not outputs:
        return None

    sens_list = re.findall(r"always\s*@\s*\(([^()]*)\)", clean)
    edge_sens = [s for s in sens_list if re.search(r"\b(?:posedge|negedge)\b", s)]
    is_seq = len(edge_sens) > 0
    clock_edge = None
    reset_type = "none"
    if is_seq:
        first_s = edge_sens[0]
        edges = re.findall(r"\b(posedge|negedge)\s+([A-Za-z_][A-Za-z0-9_]*)", first_s)
        if edges:
            clock_edge = edges[0][0]
        if len(edges) >= 2:
            rst_edge = edges[1][0]
            reset_type = "async_low" if rst_edge == "negedge" else "async_high"
        else:
            if re.search(r"\bif\s*\(\s*!\s*(?:rst|reset)\w*|\bif\s*\(\s*~?\s*(?:rst_n|resetn|aresetn)\b", clean, re.I):
                reset_type = "sync_low"
            elif re.search(r"\bif\s*\(\s*(?:rst|reset|clr|clear|sclr)\b", clean, re.I):
                reset_type = "sync_high"

    # Canonical structural hash (module-name & whitespace invariant)
    norm = re.sub(r"\bmodule\s+" + re.escape(mod_name) + r"\b", "module MOD", clean, count=1)
    norm = re.sub(r"\s+", " ", norm).strip()
    sha = hashlib.sha256(norm.encode("utf-8")).hexdigest()

    return {
        "module_name": mod_name,
        "has_parameters": bool(param_blk or params),
        "inputs": inputs,
        "outputs": outputs,
        "is_sequential": is_seq,
        "clock_edge": clock_edge,
        "reset_type": reset_type,
        "code_sha256": sha,
    }


def infer_category(spec: str, mod_name: str, existing: str = "") -> str:
    if existing and existing not in {"Miscellaneous", "rtl_design", ""}:
        return existing
    haystack = f"{mod_name} {spec}".lower()
    for cat, pat in CATEGORY_RULES:
        if re.search(pat, haystack):
            return cat
    return "Combinational Logic" if "assign" in haystack else "Miscellaneous"


def build_vietnamese_spec(spec_en: str, mod_name: str, meta: dict, category: str) -> str:
    # Check if already rich in Vietnamese diacritics
    if re.search(r"[àáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ]", spec_en.lower()):
        return spec_en.strip()

    matched_terms = []
    lower_en = spec_en.lower()
    for pat, vi_phrase in TECH_GLOSSARY:
        if re.search(pat, lower_en) and vi_phrase not in matched_terms:
            matched_terms.append(vi_phrase)

    in_desc = ", ".join(f"{k} ({w} bit)" if w > 1 else k for k, w in list(meta["inputs"].items())[:8]) or "không có"
    out_desc = ", ".join(f"{k} ({w} bit)" if w > 1 else k for k, w in list(meta["outputs"].items())[:8])
    kind_vi = "Mạch tuần tự" if meta["is_sequential"] else "Mạch tổ hợp"
    rst_map = {
        "sync_high": "reset đồng bộ tích cực cao",
        "sync_low": "reset đồng bộ tích cực thấp",
        "async_high": "reset bất đồng bộ tích cực cao",
        "async_low": "reset bất đồng bộ tích cực thấp",
        "none": "không có chân reset riêng",
    }
    cat_vi = CATEGORY_VI.get(category, category)
    func_vi = "; ".join(matched_terms[:5]) if matched_terms else cat_vi
    summary_en = re.sub(r"\s+", " ", spec_en).strip()
    if len(summary_en) > 260:
        summary_en = summary_en[:257] + "..."
    return (
        f"Thiết kế module {mod_name} ({cat_vi} - {kind_vi}, {rst_map[meta['reset_type']]}). "
        f"Chức năng chính: {func_vi}. "
        f"Cổng vào: {in_desc}. Cổng ra: {out_desc}. "
        f"Chi tiết gốc: {summary_en}"
    )


def extract_keywords(mod_name: str, category: str, spec_en: str, spec_vi: str, meta: dict) -> list[str]:
    bag = f"{mod_name} {category} {CATEGORY_VI.get(category, '')} {spec_vi[:300]} {spec_en[:300]}".lower()
    words = re.findall(r"[a-zA-Z0-9_àáảãạăắằẳẵặâấầẩẫậèéẻẽẹêếềểễệìíỉĩịòóỏõọôốồổỗộơớờởỡợùúủũụưứừửữựỳýỷỹỵđ]{3,}", bag)
    stop = {"module", "the", "and", "for", "with", "that", "this", "from", "are", "input", "output", "bit", "thiết", "cổng", "chi", "tiết", "gốc"}
    uniq = []
    seen = set()
    for w in words:
        if w not in stop and w not in seen:
            seen.add(w)
            uniq.append(w)
        if len(uniq) >= 24:
            break
    if meta["is_sequential"]:
        uniq.append("sequential")
    else:
        uniq.append("combinational")
    if meta["reset_type"] != "none":
        uniq.append(meta["reset_type"])
    return uniq


def fetch_hf_rows(dataset: str, split: str, total: int, batch: int = 100) -> list[dict]:
    collected = []
    offset = 0
    while len(collected) < total:
        take = min(batch, total - len(collected))
        for retry in range(3):
            try:
                resp = requests.get(
                    HF_ROWS_URL,
                    params={"dataset": dataset, "config": "default", "split": split, "offset": offset, "length": take},
                    timeout=25,
                )
                if resp.status_code == 200:
                    rows = [item["row"] for item in resp.json().get("rows", [])]
                    if not rows:
                        return collected
                    collected.extend(rows)
                    offset += len(rows)
                    break
                time.sleep(1.0 + retry)
            except Exception:
                time.sleep(1.0 + retry)
        else:
            break
    return collected


def curated_vietnamese_core_templates() -> list[dict]:
    """High-value verified Vietnamese/English designs covering gaps in Quartus FPGA curricula."""
    return [
        {
            "id": "vdb_core_dem_thap_phan",
            "name": "dem_thap_phan",
            "source": "VerilogDB Curated Core",
            "category": "Counter",
            "spec": "Tạo module dem_thap_phan, input clk, rst, en và output count 4 bit. Tại cạnh lên clk, nếu rst=1 thì count về 0 (reset đồng bộ ưu tiên cao nhất), nếu en=0 giữ nguyên, còn lại đếm tăng từ 0 đến 9 rồi quay về 0.",
            "golden_rtl": (
                "module dem_thap_phan(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire en,\n"
                "    output reg [3:0] count\n"
                ");\n"
                "always @(posedge clk) begin\n"
                "    if (rst)\n"
                "        count <= 4'd0;\n"
                "    else if (en) begin\n"
                "        if (count == 4'd9)\n"
                "            count <= 4'd0;\n"
                "        else\n"
                "            count <= count + 4'd1;\n"
                "    end\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_serial_bit1_counter",
            "name": "serial_bit1_counter",
            "source": "VerilogDB Curated Core",
            "category": "Counter",
            "spec": "Mạch đếm tích lũy số bit 1 nối tiếp theo xung nhịp clk. Reset đồng bộ rst mức cao đưa count 8 bit về 0. Mỗi cạnh lên clk, nếu din=1 thì tăng count thêm 1, nếu din=0 thì giữ nguyên.",
            "golden_rtl": (
                "module serial_bit1_counter(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire din,\n"
                "    output reg [7:0] count\n"
                ");\n"
                "always @(posedge clk) begin\n"
                "    if (rst)\n"
                "        count <= 8'd0;\n"
                "    else if (din)\n"
                "        count <= count + 8'd1;\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_popcount8_comb",
            "name": "popcount8_comb",
            "source": "VerilogDB Curated Core",
            "category": "Arithmetic",
            "spec": "Mạch tổ hợp đếm số lượng bit 1 song song (population count) trong một từ dữ liệu 8 bit din, xuất kết quả 4 bit count từ 0 đến 8.",
            "golden_rtl": (
                "module popcount8_comb(\n"
                "    input wire [7:0] din,\n"
                "    output reg [3:0] count\n"
                ");\n"
                "integer i;\n"
                "always @(*) begin\n"
                "    count = 4'd0;\n"
                "    for (i = 0; i < 8; i = i + 1)\n"
                "        count = count + {3'b000, din[i]};\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_sync_fifo_8x8",
            "name": "sync_fifo_8x8",
            "source": "VerilogDB Curated Core",
            "category": "Memory / FIFO",
            "spec": "Bộ đệm hàng đợi đồng bộ Synchronous FIFO sâu 8 từ, rộng 8 bit. Có clk, reset đồng bộ rst, wr_en, rd_en, din[7:0], dout[7:0], cờ báo đầy full và báo rỗng empty.",
            "golden_rtl": (
                "module sync_fifo_8x8(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire wr_en,\n"
                "    input wire rd_en,\n"
                "    input wire [7:0] din,\n"
                "    output reg [7:0] dout,\n"
                "    output wire full,\n"
                "    output wire empty\n"
                ");\n"
                "reg [7:0] mem [0:7];\n"
                "reg [2:0] wr_ptr, rd_ptr;\n"
                "reg [3:0] cnt;\n"
                "assign full = (cnt == 4'd8);\n"
                "assign empty = (cnt == 4'd0);\n"
                "always @(posedge clk) begin\n"
                "    if (rst) begin\n"
                "        wr_ptr <= 3'd0;\n"
                "        rd_ptr <= 3'd0;\n"
                "        cnt <= 4'd0;\n"
                "        dout <= 8'd0;\n"
                "    end else begin\n"
                "        if (wr_en && !full) begin\n"
                "            mem[wr_ptr] <= din;\n"
                "            wr_ptr <= wr_ptr + 3'd1;\n"
                "        end\n"
                "        if (rd_en && !empty) begin\n"
                "            dout <= mem[rd_ptr];\n"
                "            rd_ptr <= rd_ptr + 3'd1;\n"
                "        end\n"
                "        case ({wr_en && !full, rd_en && !empty})\n"
                "            2'b10: cnt <= cnt + 4'd1;\n"
                "            2'b01: cnt <= cnt - 4'd1;\n"
                "            default: cnt <= cnt;\n"
                "        endcase\n"
                "    end\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_seq_detect_1011_moore",
            "name": "seq_detect_1011_moore",
            "source": "VerilogDB Curated Core",
            "category": "Control / FSM",
            "spec": "Máy trạng thái hữu hạn FSM kiểu Moore phát hiện chuỗi bit nối tiếp 1011 có chồng lấp (overlapping). Cổng vào clk, reset đồng bộ rst, din; cổng ra detected=1 khi nhận đủ 1011.",
            "golden_rtl": (
                "module seq_detect_1011_moore(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire din,\n"
                "    output wire detected\n"
                ");\n"
                "localparam S0 = 3'd0, S1 = 3'd1, S2 = 3'd2, S3 = 3'd3, S4 = 3'd4;\n"
                "reg [2:0] state;\n"
                "always @(posedge clk) begin\n"
                "    if (rst) state <= S0;\n"
                "    else begin\n"
                "        case (state)\n"
                "            S0: state <= din ? S1 : S0;\n"
                "            S1: state <= din ? S1 : S2;\n"
                "            S2: state <= din ? S3 : S0;\n"
                "            S3: state <= din ? S4 : S2;\n"
                "            S4: state <= din ? S1 : S2;\n"
                "            default: state <= S0;\n"
                "        endcase\n"
                "    end\n"
                "end\n"
                "assign detected = (state == S4);\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_pwm_generator_8bit",
            "name": "pwm_generator_8bit",
            "source": "VerilogDB Curated Core",
            "category": "Clock & Timing",
            "spec": "Bộ điều chế độ rộng xung PWM 8 bit đồng bộ. Ngõ vào clk, rst đồng bộ mức cao, duty[7:0]. Bộ đếm tự do 8 bit tăng mỗi cạnh lên clk; pwm_out = 1 khi counter < duty, ngược lại bằng 0.",
            "golden_rtl": (
                "module pwm_generator_8bit(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire [7:0] duty,\n"
                "    output wire pwm_out\n"
                ");\n"
                "reg [7:0] cnt;\n"
                "always @(posedge clk) begin\n"
                "    if (rst) cnt <= 8'd0;\n"
                "    else cnt <= cnt + 8'd1;\n"
                "end\n"
                "assign pwm_out = (cnt < duty);\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_rising_edge_detector",
            "name": "rising_edge_detector",
            "source": "VerilogDB Curated Core",
            "category": "Clock & Timing",
            "spec": "Mạch phát hiện cạnh lên đồng bộ (rising edge detector). Tạo xung tick rộng 1 chu kỳ clock khi tín hiệu sig chuyển từ 0 lên 1. Reset đồng bộ rst mức cao.",
            "golden_rtl": (
                "module rising_edge_detector(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire sig,\n"
                "    output wire tick\n"
                ");\n"
                "reg sig_d;\n"
                "always @(posedge clk) begin\n"
                "    if (rst) sig_d <= 1'b0;\n"
                "    else sig_d <= sig;\n"
                "end\n"
                "assign tick = sig & ~sig_d;\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_universal_shift_reg8",
            "name": "universal_shift_reg8",
            "source": "VerilogDB Curated Core",
            "category": "Memory / FIFO",
            "spec": "Thanh ghi dịch đa năng 8 bit đồng bộ: mode=00 giữ nguyên, mode=01 dịch phải (nhận sin_r vào MSB), mode=10 dịch trái (nhận sin_l vào LSB), mode=11 nạp song song pdata[7:0]. Reset đồng bộ rst xóa q về 0.",
            "golden_rtl": (
                "module universal_shift_reg8(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire [1:0] mode,\n"
                "    input wire sin_l,\n"
                "    input wire sin_r,\n"
                "    input wire [7:0] pdata,\n"
                "    output reg [7:0] q\n"
                ");\n"
                "always @(posedge clk) begin\n"
                "    if (rst) q <= 8'd0;\n"
                "    else begin\n"
                "        case (mode)\n"
                "            2'b00: q <= q;\n"
                "            2'b01: q <= {sin_r, q[7:1]};\n"
                "            2'b10: q <= {q[6:0], sin_l};\n"
                "            2'b11: q <= pdata;\n"
                "        endcase\n"
                "    end\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_uart_rx_8n1",
            "name": "uart_rx_8n1",
            "source": "VerilogDB Curated Core",
            "category": "Communication / Protocol",
            "spec": "Bộ thu nối tiếp UART RX khung 8N1 với tham số CLKS_PER_BIT. Cổng vào clk, rst đồng bộ mức cao, rx; cổng ra rx_data[7:0] và xung rx_valid rộng 1 chu kỳ khi nhận xong 1 byte.",
            "golden_rtl": (
                "module uart_rx_8n1 #(parameter CLKS_PER_BIT = 16)(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire rx,\n"
                "    output reg [7:0] rx_data,\n"
                "    output reg rx_valid\n"
                ");\n"
                "localparam IDLE = 2'd0, START = 2'd1, DATA = 2'd2, STOP = 2'd3;\n"
                "reg [1:0] state;\n"
                "reg [15:0] clk_cnt;\n"
                "reg [2:0] bit_idx;\n"
                "reg [7:0] shreg;\n"
                "always @(posedge clk) begin\n"
                "    if (rst) begin\n"
                "        state <= IDLE; clk_cnt <= 16'd0; bit_idx <= 3'd0;\n"
                "        shreg <= 8'd0; rx_data <= 8'd0; rx_valid <= 1'b0;\n"
                "    end else begin\n"
                "        rx_valid <= 1'b0;\n"
                "        case (state)\n"
                "            IDLE: begin\n"
                "                clk_cnt <= 16'd0; bit_idx <= 3'd0;\n"
                "                if (!rx) state <= START;\n"
                "            end\n"
                "            START: begin\n"
                "                if (clk_cnt == (CLKS_PER_BIT - 1) / 2) begin\n"
                "                    if (!rx) begin clk_cnt <= 16'd0; state <= DATA; end\n"
                "                    else state <= IDLE;\n"
                "                end else clk_cnt <= clk_cnt + 16'd1;\n"
                "            end\n"
                "            DATA: begin\n"
                "                if (clk_cnt == CLKS_PER_BIT - 1) begin\n"
                "                    clk_cnt <= 16'd0;\n"
                "                    shreg[bit_idx] <= rx;\n"
                "                    if (bit_idx == 3'd7) state <= STOP;\n"
                "                    else bit_idx <= bit_idx + 3'd1;\n"
                "                end else clk_cnt <= clk_cnt + 16'd1;\n"
                "            end\n"
                "            STOP: begin\n"
                "                if (clk_cnt == CLKS_PER_BIT - 1) begin\n"
                "                    rx_data <= shreg;\n"
                "                    rx_valid <= 1'b1;\n"
                "                    state <= IDLE;\n"
                "                end else clk_cnt <= clk_cnt + 16'd1;\n"
                "            end\n"
                "        endcase\n"
                "    end\n"
                "end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_alu8_flags",
            "name": "alu8_flags",
            "source": "VerilogDB Curated Core",
            "category": "Arithmetic",
            "spec": "Khối ALU 8 bit tổ hợp có cờ zero và carry: op=000 cộng, 001 trừ, 010 AND, 011 OR, 100 XOR, 101 dịch trái 1 bit, 110 dịch phải logic 1 bit, 111 so sánh a < b.",
            "golden_rtl": (
                "module alu8_flags(\n"
                "    input wire [7:0] a,\n"
                "    input wire [7:0] b,\n"
                "    input wire [2:0] op,\n"
                "    output reg [7:0] result,\n"
                "    output reg carry,\n"
                "    output wire zero\n"
                ");\n"
                "always @(*) begin\n"
                "    carry = 1'b0;\n"
                "    result = 8'd0;\n"
                "    case (op)\n"
                "        3'b000: {carry, result} = a + b;\n"
                "        3'b001: {carry, result} = a - b;\n"
                "        3'b010: result = a & b;\n"
                "        3'b011: result = a | b;\n"
                "        3'b100: result = a ^ b;\n"
                "        3'b101: {carry, result} = {a, 1'b0};\n"
                "        3'b110: result = a >> 1;\n"
                "        3'b111: result = (a < b) ? 8'd1 : 8'd0;\n"
                "    endcase\n"
                "end\n"
                "assign zero = (result == 8'd0);\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_vending_15k",
            "name": "vending_machine_15k",
            "source": "VerilogDB Curated Core",
            "category": "Control / FSM",
            "spec": "Máy bán nước tự động FSM đồng bộ tại cạnh lên clk, reset đồng bộ rst=1 đưa tích lũy về 0, dispense=0, change=0. Ngõ vào coin[1:0] (00: 0, 01: 5k, 10: 10k). Giá 15k: khi tổng mới >= 15k thì chốt dispense=1, change=(tổng mới > 15k) và đưa tích lũy về 0; chưa đủ 15k thì lưu tích lũy mới và dispense=0, change=0.",
            "golden_rtl": (
                "module vending_machine_15k(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire [1:0] coin,\n"
                "    output reg dispense,\n"
                "    output reg change\n"
                ");\n"
                "reg [4:0] acc, add_val, next_tot;\n"
                "always @(*) begin\n"
                "    case (coin)\n"
                "        2'b01: add_val = 5'd5;\n"
                "        2'b10: add_val = 5'd10;\n"
                "        default: add_val = 5'd0;\n"
                "    endcase\n"
                "    next_tot = acc + add_val;\n"
                "end\n"
                "always @(posedge clk) begin\n"
                "    if (rst) begin\n"
                "        acc <= 5'd0; dispense <= 1'b0; change <= 1'b0;\n"
                "    end else if (next_tot >= 5'd15) begin\n"
                "        acc <= 5'd0; dispense <= 1'b1; change <= (next_tot > 5'd15) ? 1'b1 : 1'b0;\n"
                "    end else begin\n"
                "        acc <= next_tot; dispense <= 1'b0; change <= 1'b0;\n"
                "    end\n"
                "end\n"
                "endmodule\n"
            ),
        },
    ]


def verify_iverilog_batch(candidates: list[dict], iv_exe: str) -> list[dict]:
    """Compile every candidate through Icarus Verilog (-g2005); keep only 100% clean Verilog-2001/2005 modules."""
    verified = []
    with tempfile.TemporaryDirectory() as tmp:
        wd = Path(tmp)
        chunk_size = 40
        for start in range(0, len(candidates), chunk_size):
            chunk = candidates[start : start + chunk_size]
            renamed_pieces = []
            for idx, item in enumerate(chunk):
                mod = item["_meta"]["module_name"]
                alias = f"vdb_chk_{idx}"
                aliased = re.sub(r"\bmodule\s+" + re.escape(mod) + r"\b", f"module {alias}", item["golden_rtl"], count=1)
                renamed_pieces.append(aliased)
            batch_file = wd / "batch.v"
            batch_file.write_text("\n\n".join(renamed_pieces), encoding="utf-8", errors="ignore")
            proc = subprocess.run(
                [iv_exe, "-g2005", "-o", str(wd / "batch.vvp"), str(batch_file)],
                capture_output=True,
                text=True,
                timeout=30,
                errors="replace",
            )
            if proc.returncode == 0:
                verified.extend(chunk)
            else:
                # Fall back to individual verification for this chunk so one bad design never drops neighbours
                for idx, item in enumerate(chunk):
                    single = wd / f"one_{idx}.v"
                    single.write_text(item["golden_rtl"], encoding="utf-8", errors="ignore")
                    p1 = subprocess.run(
                        [iv_exe, "-g2005", "-o", str(wd / "one.vvp"), str(single)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        errors="replace",
                    )
                    if p1.returncode == 0:
                        verified.append(item)
    return verified


def verify_quartus_sample(entries: list[dict], limit: int = 12) -> int:
    """Run real Quartus II Analysis & Synthesis on representative core modules and extract true FPGA LE/FF PPA."""
    qmap = find_quartus_map()
    if not qmap or not Path(qmap).is_file():
        return 0
    checked = 0
    # Prioritize curated core + diverse categories
    seen_cats = set()
    targets = []
    for e in entries:
        if e["source"] == "VerilogDB Curated Core" or e["category"] not in seen_cats:
            targets.append(e)
            seen_cats.add(e["category"])
        if len(targets) >= limit:
            break

    with tempfile.TemporaryDirectory() as tmp:
        wd = Path(tmp)
        for idx, e in enumerate(targets):
            proj_dir = wd / f"q_{idx}"
            proj_dir.mkdir()
            top = e["module_name"]
            rtl_file = proj_dir / f"{top}.v"
            rtl_file.write_text(e["golden_rtl"], encoding="utf-8")
            (proj_dir / f"{top}.qpf").write_text(f'PROJECT_REVISION = "{top}"\n', encoding="ascii")
            (proj_dir / f"{top}.qsf").write_text(
                'set_global_assignment -name FAMILY "Cyclone II"\n'
                "set_global_assignment -name DEVICE EP2C35F672C6\n"
                f"set_global_assignment -name TOP_LEVEL_ENTITY {top}\n"
                f'set_global_assignment -name VERILOG_FILE "{top}.v"\n',
                encoding="ascii",
            )
            try:
                proc = subprocess.run(
                    [qmap, top, "-c", top],
                    cwd=proj_dir,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    errors="replace",
                )
                if proc.returncode == 0:
                    ppa = SynthesisProfiler.parse_quartus_map_summary(str(proj_dir), top)
                    if ppa.get("logic_elements") is not None:
                        e["quartus_verified"] = True
                        e["ppa"] = {
                            "source": "Quartus II 13.0sp1 Cyclone II",
                            "logic_elements": ppa["logic_elements"],
                            "registers": ppa["total_registers"],
                            "pins": ppa["total_pins"],
                            "memory_bits": ppa["memory_bits"],
                            "dsp_blocks": ppa["dsp_blocks"],
                        }
                        checked += 1
            except Exception:
                pass
            shutil.rmtree(proj_dir, ignore_errors=True)
    return checked


def curate(openrtl_limit: int, rtlcoder_limit: int, quartus_samples: int) -> dict:
    KB_DIR.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists() and not BACKUP_PATH.exists():
        shutil.copy2(DB_PATH, BACKUP_PATH)

    raw_pool: list[dict] = []

    # 1. Curated Vietnamese FPGA core designs
    raw_pool.extend(curated_vietnamese_core_templates())

    # 2. Existing local hardware_db.json (or raw backup on re-runs)
    seed_file = BACKUP_PATH if BACKUP_PATH.exists() else DB_PATH
    if seed_file.exists():
        existing = json.loads(seed_file.read_text(encoding="utf-8", errors="replace"))
        for row in existing:
            raw_pool.append({
                "id": row.get("id") or f"local_{len(raw_pool)}",
                "name": row.get("name") or row.get("module_name") or "design",
                "source": row.get("source") or "Local Hardware DB",
                "category": row.get("category") or "",
                "spec": row.get("spec") or "",
                "golden_rtl": row.get("golden_rtl") or "",
                "golden_tb": row.get("golden_tb") or "",
            })
    print(f"[1/5] Loaded local & core designs: {len(raw_pool)}", flush=True)

    # 3. NVIDIA VerilogEval v2 Spec-to-RTL from Hugging Face
    ve_rows = fetch_hf_rows("dakies/nvlabs-verilogeval-v2-spec-to-rtl", "test", 160)
    for r in ve_rows:
        pid = r.get("problem_id", "")
        clean_name = re.sub(r"^Prob\d+_", "", pid) or pid
        raw_pool.append({
            "id": f"ve2_{pid}",
            "name": clean_name,
            "source": "NVIDIA VerilogEval v2 (HF)",
            "category": "",
            "spec": (r.get("prompt") or "").strip(),
            "golden_rtl": r.get("ref") or "",
            "golden_tb": "",
        })
    print(f"[2/5] Retrieved NVIDIA VerilogEval v2 rows: {len(ve_rows)}", flush=True)

    # 4. OpenRTLSet Permissive Verified (MIT/BSD/Apache) from Hugging Face
    ors_rows = fetch_hf_rows("theepicflyer/openrtlset-permissive-verified", "train", openrtl_limit)
    kept_ors = 0
    for r in ors_rows:
        if r.get("language") != "verilog":
            continue
        comp = r.get("completion") or ""
        if not (40 <= len(comp) <= 3200):
            continue
        top_hint = r.get("verification_top") or r.get("id") or "ors_mod"
        raw_pool.append({
            "id": str(r.get("id") or f"ors_{kept_ors}"),
            "name": str(top_hint),
            "source": "OpenRTLSet Permissive Verified (HF)",
            "category": "",
            "spec": (r.get("prompt") or "").strip(),
            "golden_rtl": comp,
            "golden_tb": "",
        })
        kept_ors += 1
    print(f"[3/5] Retrieved OpenRTLSet rows: {len(ors_rows)} (filtered length/lang: {kept_ors})", flush=True)

    # 5. Expanded RTLCoder from Hugging Face
    rc_rows = fetch_hf_rows("LLM4Code/expanded_rtlcoder_12k", "train", rtlcoder_limit)
    kept_rc = 0
    for idx, r in enumerate(rc_rows):
        sol = r.get("canonical_solution") or ""
        if not sol and isinstance(r.get("Response"), str):
            sol = r["Response"]
        if not (40 <= len(sol) <= 3200):
            continue
        raw_pool.append({
            "id": f"rtlcoder_{idx:04d}",
            "name": f"rtlcoder_{idx:04d}",
            "source": "HKUST RTLCoder-12k (HF)",
            "category": "",
            "spec": (r.get("Instruction") or "").strip(),
            "golden_rtl": sol,
            "golden_tb": "",
        })
        kept_rc += 1
    print(f"[4/5] Retrieved RTLCoder rows: {len(rc_rows)} (filtered length: {kept_rc})", flush=True)

    # Normalize, convert SV->V2001, extract metadata, and deduplicate by canonical SHA-256
    normalized_candidates = []
    seen_hashes = set()
    used_ids = set()
    drop_reasons = Counter()

    for raw in raw_pool:
        spec_text = (raw.get("spec") or "").strip()
        if len(spec_text) < 12:
            drop_reasons["empty_spec"] += 1
            continue
        clean_rtl = extract_clean_module(raw.get("golden_rtl") or "", fallback_name=raw.get("name") or "")
        if not clean_rtl or len(clean_rtl) > 3200:
            drop_reasons["unsynthesizable_or_multi_module"] += 1
            continue
        meta = analyze_rtl_metadata(clean_rtl)
        if not meta:
            drop_reasons["port_parse_failed"] += 1
            continue
        if meta["code_sha256"] in seen_hashes:
            drop_reasons["duplicate_structure"] += 1
            continue
        seen_hashes.add(meta["code_sha256"])

        rec_id = str(raw["id"])
        if rec_id in used_ids:
            rec_id = f"{rec_id}_{len(used_ids)}"
        used_ids.add(rec_id)

        raw_copy = dict(raw)
        raw_copy["id"] = rec_id
        raw_copy["golden_rtl"] = clean_rtl
        raw_copy["_meta"] = meta
        normalized_candidates.append(raw_copy)

    print(
        f"[4.5/5] Normalized & deduplicated candidates: {len(normalized_candidates)} "
        f"(dropped: {dict(drop_reasons)})",
        flush=True,
    )

    iv = find_iverilog()
    if not iv:
        raise RuntimeError("Icarus Verilog not found for EDA verification gate.")
    verified = verify_iverilog_batch(normalized_candidates, iv["iverilog"])
    drop_reasons["iverilog_compile_failed"] = len(normalized_candidates) - len(verified)
    print(f"[5/5] Passed Icarus Verilog-2005 compilation gate: {len(verified)}/{len(normalized_candidates)}", flush=True)

    # Build final VerilogDB records with static/Quartus PPA & bilingual VI/EN specs
    final_entries = []
    with tempfile.TemporaryDirectory() as tmp_rtl_dir:
        tmp_dir = Path(tmp_rtl_dir)
        for idx, item in enumerate(verified):
            meta = item["_meta"]
            mod_name = meta["module_name"]
            spec_orig = item["spec"].strip()
            cat = infer_category(spec_orig, mod_name, item.get("category", ""))
            spec_vi = build_vietnamese_spec(spec_orig, mod_name, meta, cat)
            keywords = extract_keywords(mod_name, cat, spec_orig, spec_vi, meta)

            rtl_path = tmp_dir / f"m_{idx}.v"
            rtl_path.write_text(item["golden_rtl"], encoding="utf-8")
            est = SynthesisProfiler.estimate_static_resources(str(rtl_path))
            rtl_path.unlink(missing_ok=True)

            port_list = (
                [{"name": k, "direction": "input", "width": w} for k, w in meta["inputs"].items()]
                + [{"name": k, "direction": "output", "width": w} for k, w in meta["outputs"].items()]
            )

            final_entries.append({
                "id": item["id"],
                "name": item["name"] if item["name"] and not item["name"].startswith("ors-") else mod_name,
                "module_name": mod_name,
                "source": item["source"],
                "category": cat,
                "spec": spec_orig,
                "spec_vi": spec_vi,
                "ports": port_list,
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
                    "pins": est.get("total_pins", len(port_list)),
                },
                "code_sha256": meta["code_sha256"],
                "golden_rtl": item["golden_rtl"],
                "golden_tb": item.get("golden_tb") or "",
                "keywords": keywords,
            })

    q_count = verify_quartus_sample(final_entries, limit=quartus_samples)
    print(f" -> Quartus II hardware synthesis verified on {q_count} anchor modules.", flush=True)

    DB_PATH.write_text(json.dumps(final_entries, ensure_ascii=False, indent=2), encoding="utf-8")

    stats = {
        "total_verified_entries": len(final_entries),
        "raw_candidates_inspected": len(raw_pool),
        "drop_reasons": dict(drop_reasons),
        "quartus_synthesized_anchors": q_count,
        "by_source": dict(Counter(e["source"] for e in final_entries)),
        "by_category": dict(Counter(e["category"] for e in final_entries)),
        "by_reset_type": dict(Counter(e["reset_type"] for e in final_entries)),
        "sequential_count": sum(1 for e in final_entries if e["is_sequential"]),
        "combinational_count": sum(1 for e in final_entries if not e["is_sequential"]),
        "bilingual_vi_count": sum(1 for e in final_entries if e.get("spec_vi")),
    }
    STATS_PATH.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Fetch, normalize, and EDA-verify VerilogDB.")
    p.add_argument("--openrtl", type=int, default=900)
    p.add_argument("--rtlcoder", type=int, default=700)
    p.add_argument("--quartus-samples", type=int, default=12)
    res = curate(p.parse_args().openrtl, p.parse_args().rtlcoder, p.parse_args().quartus_samples)
    print(json.dumps(res, ensure_ascii=False, indent=2))
