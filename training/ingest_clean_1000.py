"""Ingest verified Vietnamese-annotated dataset_1000_clean (+ meta + verification)
and canonical protocol/control anchors into VerilogDB (`knowledge_base/hardware_db.json`)
and export stratified clean Vietnamese RTL pairs (`training/data/clean_1000_lora.jsonl`)
for KL-regularized Output LoRA training.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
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
    verify_iverilog_batch,
    verify_quartus_sample,
)
from eda_finder import find_iverilog  # noqa: E402
from synthesis_profiler import SynthesisProfiler  # noqa: E402
from verilog_linter import VerilogLinter  # noqa: E402

LORA_SUPP_PATH = HERE / "data" / "clean_1000_lora.jsonl"

CATEGORY_MAP = {
    "UART / Serial": "Communication / Protocol",
    "Signal Conditioning": "Clock & Timing",
    "PWM": "Clock & Timing",
    "Arithmetic / ALU": "Arithmetic",
    "Codecs / MUX": "Combinational Logic",
    "Codecs / DEMUX": "Combinational Logic",
    "Decoder": "Combinational Logic",
    "Encoder": "Combinational Logic",
    "Display": "Combinational Logic",
    "Memory / Storage": "Memory / FIFO",
    "Register File": "Memory / FIFO",
    "Register": "Memory / FIFO",
    "Counter / LFSR": "Counter",
}


def canonical_protocol_anchors() -> list[dict]:
    """High-reliability IEEE 1364-2001 protocol & control anchors verified for Quartus II."""
    return [
        {
            "id": "vdb_core_uart_tx_8n1",
            "name": "uart_tx_8n1",
            "source": "VerilogDB Curated Core",
            "category": "Communication / Protocol",
            "spec": (
                "Bộ phát UART TX 8-bit chuẩn 8-N-1 (1 Start bit = 0, 8 Data bits từ LSB đến MSB, 1 Stop bit = 1) "
                "tại cạnh lên clk, reset đồng bộ rst=1 đưa tx_serial=1 và tx_busy=0. Tốc độ 1 bit mỗi chu kỳ clock: "
                "khi rảnh tx_serial=1, tx_busy=0; khi tx_start=1 thì chốt tx_data[7:0], phát ngay Start bit (0) "
                "và giữ tx_busy=1 xuyên suốt đủ 10 chu kỳ truyền (1 Start + 8 Data + 1 Stop), sau đó về IDLE."
            ),
            "golden_rtl": (
                "module uart_tx_8n1(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire tx_start,\n"
                "    input wire [7:0] tx_data,\n"
                "    output reg tx_serial,\n"
                "    output reg tx_busy\n"
                ");\n"
                "    reg [8:0] shreg;\n"
                "    reg [3:0] bit_cnt;\n"
                "    always @(posedge clk) begin\n"
                "        if (rst) begin\n"
                "            tx_serial <= 1'b1;\n"
                "            tx_busy   <= 1'b0;\n"
                "            shreg     <= 9'h1FF;\n"
                "            bit_cnt   <= 4'd0;\n"
                "        end else if (!tx_busy) begin\n"
                "            tx_serial <= 1'b1;\n"
                "            if (tx_start) begin\n"
                "                shreg     <= {1'b1, tx_data};\n"
                "                tx_serial <= 1'b0;\n"
                "                bit_cnt   <= 4'd0;\n"
                "                tx_busy   <= 1'b1;\n"
                "            end\n"
                "        end else begin\n"
                "            if (bit_cnt < 4'd9) begin\n"
                "                tx_serial <= shreg[0];\n"
                "                shreg     <= {1'b1, shreg[8:1]};\n"
                "                bit_cnt   <= bit_cnt + 4'd1;\n"
                "            end else begin\n"
                "                tx_serial <= 1'b1;\n"
                "                tx_busy   <= 1'b0;\n"
                "                bit_cnt   <= 4'd0;\n"
                "            end\n"
                "        end\n"
                "    end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_uart_tx_8n1_baud",
            "name": "uart_tx_8n1_baud",
            "source": "VerilogDB Curated Core",
            "category": "Communication / Protocol",
            "spec": (
                "Bộ phát UART TX 8-bit chuẩn 8-N-1 có bộ chia tốc độ baud (CLKS_PER_BIT chu kỳ mỗi bit), "
                "reset đồng bộ rst=1 đưa tx_serial=1, tx_busy=0, tx_done=0. Khi tx_start=1 lúc rảnh, truyền "
                "1 Start bit (0), 8 Data bits LSB->MSB, 1 Stop bit (1), giữ tx_busy=1 hết khung 10 bit."
            ),
            "golden_rtl": (
                "module uart_tx_8n1_baud #(parameter CLKS_PER_BIT = 8)(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire tx_start,\n"
                "    input wire [7:0] tx_data,\n"
                "    output reg tx_serial,\n"
                "    output reg tx_busy,\n"
                "    output reg tx_done\n"
                ");\n"
                "    reg [15:0] baud_cnt;\n"
                "    reg [3:0] bit_cnt;\n"
                "    reg [8:0] shreg;\n"
                "    always @(posedge clk) begin\n"
                "        if (rst) begin\n"
                "            tx_serial <= 1'b1;\n"
                "            tx_busy   <= 1'b0;\n"
                "            tx_done   <= 1'b0;\n"
                "            baud_cnt  <= 16'd0;\n"
                "            bit_cnt   <= 4'd0;\n"
                "            shreg     <= 9'h1FF;\n"
                "        end else begin\n"
                "            tx_done <= 1'b0;\n"
                "            if (!tx_busy) begin\n"
                "                tx_serial <= 1'b1;\n"
                "                if (tx_start) begin\n"
                "                    shreg     <= {1'b1, tx_data};\n"
                "                    tx_serial <= 1'b0;\n"
                "                    baud_cnt  <= 16'd0;\n"
                "                    bit_cnt   <= 4'd0;\n"
                "                    tx_busy   <= 1'b1;\n"
                "                end\n"
                "            end else if (baud_cnt < CLKS_PER_BIT - 1) begin\n"
                "                baud_cnt <= baud_cnt + 16'd1;\n"
                "            end else begin\n"
                "                baud_cnt <= 16'd0;\n"
                "                if (bit_cnt < 4'd9) begin\n"
                "                    tx_serial <= shreg[0];\n"
                "                    shreg     <= {1'b1, shreg[8:1]};\n"
                "                    bit_cnt   <= bit_cnt + 4'd1;\n"
                "                end else begin\n"
                "                    tx_serial <= 1'b1;\n"
                "                    tx_busy   <= 1'b0;\n"
                "                    tx_done   <= 1'b1;\n"
                "                    bit_cnt   <= 4'd0;\n"
                "                end\n"
                "            end\n"
                "        end\n"
                "    end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_spi_master_8bit",
            "name": "spi_master_8bit",
            "source": "VerilogDB Curated Core",
            "category": "Communication / Protocol",
            "spec": (
                "Bộ điều khiển SPI Master 8-bit Mode 0 (CPOL=0, CPHA=0) đồng bộ clk, reset đồng bộ rst=1. "
                "Khi start=1 lúc rảnh, kéo cs_n=0, dịch 8 bit MSB trước trên mosi và lấy mẫu miso tại cạnh lên sclk."
            ),
            "golden_rtl": (
                "module spi_master_8bit(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire start,\n"
                "    input wire [7:0] tx_byte,\n"
                "    input wire miso,\n"
                "    output reg sclk,\n"
                "    output reg cs_n,\n"
                "    output reg mosi,\n"
                "    output reg [7:0] rx_byte,\n"
                "    output reg busy\n"
                ");\n"
                "    reg [7:0] sh_tx, sh_rx;\n"
                "    reg [3:0] bit_cnt;\n"
                "    always @(posedge clk) begin\n"
                "        if (rst) begin\n"
                "            sclk <= 1'b0; cs_n <= 1'b1; mosi <= 1'b0;\n"
                "            rx_byte <= 8'd0; busy <= 1'b0; sh_tx <= 8'd0; sh_rx <= 8'd0; bit_cnt <= 4'd0;\n"
                "        end else if (!busy) begin\n"
                "            sclk <= 1'b0; cs_n <= 1'b1;\n"
                "            if (start) begin\n"
                "                cs_n <= 1'b0; busy <= 1'b1; bit_cnt <= 4'd0;\n"
                "                sh_tx <= tx_byte; mosi <= tx_byte[7];\n"
                "            end\n"
                "        end else if (!sclk) begin\n"
                "            sclk <= 1'b1;\n"
                "            sh_rx <= {sh_rx[6:0], miso};\n"
                "        end else begin\n"
                "            sclk <= 1'b0;\n"
                "            if (bit_cnt == 4'd7) begin\n"
                "                busy <= 1'b0; cs_n <= 1'b1; rx_byte <= sh_rx;\n"
                "            end else begin\n"
                "                bit_cnt <= bit_cnt + 4'd1;\n"
                "                sh_tx <= {sh_tx[6:0], 1'b0};\n"
                "                mosi <= sh_tx[6];\n"
                "            end\n"
                "        end\n"
                "    end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_debouncer_sync",
            "name": "debouncer_sync",
            "source": "VerilogDB Curated Core",
            "category": "Clock & Timing",
            "spec": (
                "Mạch chống dội nút nhấn đồng bộ (Button Debouncer) tại cạnh lên clk, reset đồng bộ rst=1. "
                "Đồng bộ hóa tín hiệu noisy_in qua 2 flip-flop và chỉ cập nhật clean_out khi tín hiệu giữ ổn định đủ chu kỳ."
            ),
            "golden_rtl": (
                "module debouncer_sync #(parameter STABLE_CYCLES = 4)(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    input wire noisy_in,\n"
                "    output reg clean_out\n"
                ");\n"
                "    reg sync_0, sync_1;\n"
                "    reg [7:0] cnt;\n"
                "    always @(posedge clk) begin\n"
                "        if (rst) begin\n"
                "            sync_0 <= 1'b0; sync_1 <= 1'b0; cnt <= 8'd0; clean_out <= 1'b0;\n"
                "        end else begin\n"
                "            sync_0 <= noisy_in;\n"
                "            sync_1 <= sync_0;\n"
                "            if (sync_1 == clean_out) begin\n"
                "                cnt <= 8'd0;\n"
                "            end else if (cnt >= STABLE_CYCLES - 1) begin\n"
                "                clean_out <= sync_1;\n"
                "                cnt <= 8'd0;\n"
                "            end else begin\n"
                "                cnt <= cnt + 8'd1;\n"
                "            end\n"
                "        end\n"
                "    end\n"
                "endmodule\n"
            ),
        },
        {
            "id": "vdb_core_traffic_light_sync",
            "name": "traffic_light_sync",
            "source": "VerilogDB Curated Core",
            "category": "Control / FSM",
            "spec": (
                "FSM đèn giao thông kiểu Moore tại cạnh lên clk, reset đồng bộ rst=1 đưa về trạng thái XANH "
                "(xanh=1, vang=0, do=0) và bộ đếm về 0. Chu trình lặp: XANH 3 chu kỳ, VÀNG 1 chu kỳ, ĐỎ 3 chu kỳ rồi về XANH. "
                "Giải mã ngõ ra tổ hợp từ thanh ghi state để không bị trễ 1 chu kỳ."
            ),
            "golden_rtl": (
                "module traffic_light_sync(\n"
                "    input wire clk,\n"
                "    input wire rst,\n"
                "    output wire xanh,\n"
                "    output wire vang,\n"
                "    output wire do_out\n"
                ");\n"
                "    localparam S_XANH = 2'd0, S_VANG = 2'd1, S_DO = 2'd2;\n"
                "    reg [1:0] state;\n"
                "    reg [3:0] cnt;\n"
                "    assign xanh   = (state == S_XANH);\n"
                "    assign vang   = (state == S_VANG);\n"
                "    assign do_out = (state == S_DO);\n"
                "    always @(posedge clk) begin\n"
                "        if (rst) begin\n"
                "            state <= S_XANH;\n"
                "            cnt   <= 4'd0;\n"
                "        end else begin\n"
                "            case (state)\n"
                "                S_XANH: begin\n"
                "                    if (cnt == 4'd2) begin\n"
                "                        state <= S_VANG;\n"
                "                        cnt   <= 4'd0;\n"
                "                    end else begin\n"
                "                        cnt <= cnt + 4'd1;\n"
                "                    end\n"
                "                end\n"
                "                S_VANG: begin\n"
                "                    state <= S_DO;\n"
                "                    cnt   <= 4'd0;\n"
                "                end\n"
                "                S_DO: begin\n"
                "                    if (cnt == 4'd2) begin\n"
                "                        state <= S_XANH;\n"
                "                        cnt   <= 4'd0;\n"
                "                    end else begin\n"
                "                        cnt <= cnt + 4'd1;\n"
                "                    end\n"
                "                end\n"
                "                default: begin\n"
                "                    state <= S_XANH;\n"
                "                    cnt   <= 4'd0;\n"
                "                end\n"
                "            endcase\n"
                "        end\n"
                "    end\n"
                "endmodule\n"
            ),
        },
    ]


def clean_vietnamese_spec_from_markdown(md_input: str, mod_name: str) -> str:
    """Condense markdown-formatted `input` from dataset_1000_clean into a crisp bilingual-friendly spec."""
    lines = []
    for raw_ln in md_input.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("# Tên module:") or ln.startswith("## Nguồn đề bài:"):
            continue
        if ln.startswith("## "):
            continue
        if "Thiết kế tham chiếu đã được thẩm định" in ln:
            continue
        ln = re.sub(r"^-\s*", "", ln)
        lines.append(ln)
    joined = " ".join(lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    return f"Module {mod_name}: {joined}" if joined else f"Thiết kế module {mod_name}"


def ingest(clean_path: Path, meta_path: Path, verif_path: Path) -> dict:
    clean_rows = json.loads(clean_path.read_text(encoding="utf-8"))
    meta_rows = json.loads(meta_path.read_text(encoding="utf-8"))
    verif_obj = json.loads(verif_path.read_text(encoding="utf-8"))
    verif_items = verif_obj.get("items", {})

    if len(clean_rows) != len(meta_rows):
        raise ValueError(f"Mismatched row counts: clean={len(clean_rows)}, meta={len(meta_rows)}")

    existing_entries: list[dict] = json.loads(DB_PATH.read_text(encoding="utf-8")) if DB_PATH.exists() else []
    by_sha: dict[str, dict] = {e["code_sha256"]: e for e in existing_entries if e.get("code_sha256")}
    used_ids: set[str] = {e["id"] for e in existing_entries if e.get("id")}

    new_candidates: list[dict] = []
    enriched_existing = 0
    skipped_unverified = 0
    skipped_parse = 0

    # 1. Queue canonical protocol/control anchors first (placed at front of DB for priority retrieval)
    anchor_candidates = []
    for anc in canonical_protocol_anchors():
        clean_rtl = extract_clean_module(anc["golden_rtl"], fallback_name=anc["name"])
        clean_rtl = VerilogLinter.sanitize_verilog_code(clean_rtl, normalize_sv=True)
        meta = analyze_rtl_metadata(clean_rtl)
        if not meta:
            continue
        if meta["code_sha256"] in by_sha or anc["id"] in used_ids:
            # Replace existing anchor in place if same id
            existing_entries = [e for e in existing_entries if e.get("id") != anc["id"]]
            by_sha.pop(meta["code_sha256"], None)
        used_ids.add(anc["id"])
        anc_copy = dict(anc)
        anc_copy["golden_rtl"] = clean_rtl
        anc_copy["_meta"] = meta
        anc_copy["_spec_vi"] = anc["spec"]
        anchor_candidates.append(anc_copy)

    # 2. Process all 1,000 rows from dataset_1000_clean
    lora_by_cat: dict[str, list[dict]] = defaultdict(list)

    for idx, (row, m_info) in enumerate(zip(clean_rows, meta_rows)):
        v_rec = verif_items.get(str(idx))
        if v_rec is not None and not v_rec.get("passed", False):
            skipped_unverified += 1
            continue

        raw_cat = m_info.get("category") or ""
        raw_name = m_info.get("name") or m_info.get("orig_id") or f"clean1k_{idx:04d}"
        raw_input = row.get("input") or ""
        raw_output = row.get("output") or ""

        # Disambiguate synthetic even-parity `uart_tx_*n1_*div` in Tier B from standard no-parity `8N1`
        if raw_cat == "UART / Serial" and "parity chẵn" in raw_input and "n1_" in raw_name:
            fixed_name = raw_name.replace("n1_", "e1_")
            raw_output = raw_output.replace(raw_name, fixed_name)
            raw_input = raw_input.replace(raw_name, fixed_name)
            raw_name = fixed_name

        clean_rtl = extract_clean_module(raw_output, fallback_name=raw_name)
        if not clean_rtl:
            skipped_parse += 1
            continue
        clean_rtl = VerilogLinter.sanitize_verilog_code(clean_rtl, normalize_sv=True)
        meta = analyze_rtl_metadata(clean_rtl)
        if not meta:
            skipped_parse += 1
            continue

        mod_name = meta["module_name"]
        spec_vi = clean_vietnamese_spec_from_markdown(raw_input, mod_name)
        mapped_cat = CATEGORY_MAP.get(raw_cat) or infer_category(spec_vi, mod_name, raw_cat)

        # Collect compact, clean (Vietnamese spec -> pure Verilog-2001) rows for Output LoRA training
        # Exclude even-parity synthetic UART variants so LoRA learns standard 8-N-1 framing cleanly
        if len(clean_rtl) <= 950 and "e1_" not in mod_name:
            lora_by_cat[raw_cat or mapped_cat].append({
                "family": f"clean1k_{raw_cat or mapped_cat}",
                "width": max(list(meta["inputs"].values()) + list(meta["outputs"].values()) + [1]),
                "mode": "seq" if meta["is_sequential"] else "comb",
                "top": mod_name,
                "prompt": spec_vi,
                "rtl": clean_rtl.strip(),
            })

        sha = meta["code_sha256"]
        if sha in by_sha:
            ex = by_sha[sha]
            if "module_name" in ex:
                # Upgrade existing entry with human-grade native Vietnamese spec & keywords!
                ex["spec_vi"] = spec_vi
                ex["keywords"] = extract_keywords(ex["module_name"], ex["category"], ex["spec"], spec_vi, meta)
                enriched_existing += 1
            continue

        rec_id = f"vdb_c1k_{raw_name}"
        rec_id = re.sub(r"[^A-Za-z0-9_]", "_", rec_id)
        if rec_id in used_ids:
            rec_id = f"{rec_id}_{idx}"
        used_ids.add(rec_id)
        by_sha[sha] = {"id": rec_id}  # reserve hash against intra-batch duplicates

        new_candidates.append({
            "id": rec_id,
            "name": mod_name,
            "source": f"Dataset-1000-Clean ({m_info.get('source', 'ModelSim Verified')})",
            "category": mapped_cat,
            "spec": spec_vi,
            "_spec_vi": spec_vi,
            "golden_rtl": clean_rtl,
            "golden_tb": "",
            "_meta": meta,
        })

    iv = find_iverilog()
    if not iv:
        raise RuntimeError("Icarus Verilog not found.")

    verified_anchors = verify_iverilog_batch(anchor_candidates, iv["iverilog"])
    verified_new = verify_iverilog_batch(new_candidates, iv["iverilog"])

    def materialize(items: list[dict]) -> list[dict]:
        built = []
        with tempfile.TemporaryDirectory() as tmp_d:
            td = Path(tmp_d)
            for k_idx, item in enumerate(items):
                meta = item["_meta"]
                mod_name = meta["module_name"]
                cat = item["category"]
                spec_vi = item["_spec_vi"]
                spec_orig = item["spec"]
                kws = extract_keywords(mod_name, cat, spec_orig, spec_vi, meta)
                p_rtl = td / f"c_{k_idx}.v"
                p_rtl.write_text(item["golden_rtl"], encoding="utf-8")
                est = SynthesisProfiler.estimate_static_resources(str(p_rtl))
                p_rtl.unlink(missing_ok=True)
                ports = (
                    [{"name": k, "direction": "input", "width": w} for k, w in meta["inputs"].items()]
                    + [{"name": k, "direction": "output", "width": w} for k, w in meta["outputs"].items()]
                )
                built.append({
                    "id": item["id"],
                    "name": item["name"],
                    "module_name": mod_name,
                    "source": item["source"],
                    "category": cat,
                    "spec": spec_orig,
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
                })
        return built

    anchor_entries = materialize(verified_anchors)
    q_anchors = verify_quartus_sample(anchor_entries, limit=len(anchor_entries))
    added_entries = materialize(verified_new)

    # Also include canonical anchors in LoRA supplement so Qwen LoRA learns standard 8-N-1 UART TX & Debouncer
    lora_rows: list[dict] = []
    for ae in anchor_entries:
        if len(ae["golden_rtl"]) <= 1100:
            lora_rows.append({
                "family": f"anchor_{ae['name']}",
                "width": 8,
                "mode": "seq" if ae["is_sequential"] else "comb",
                "top": ae["module_name"],
                "prompt": ae["spec_vi"],
                "rtl": ae["golden_rtl"].strip(),
            })
    # Stratified sample across all 20 categories from dataset_1000_clean (up to 6 per category -> ~115 diverse rows)
    for cat_key in sorted(lora_by_cat.keys()):
        bucket = lora_by_cat[cat_key]
        step = max(1, len(bucket) // 6)
        chosen = bucket[::step][:6]
        lora_rows.extend(chosen)

    LORA_SUPP_PATH.parent.mkdir(parents=True, exist_ok=True)
    LORA_SUPP_PATH.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in lora_rows) + "\n",
        encoding="utf-8",
    )

    merged_db = anchor_entries + existing_entries + added_entries
    DB_PATH.write_text(json.dumps(merged_db, ensure_ascii=False, indent=2), encoding="utf-8")

    stats = {
        "total_verified_entries": len(merged_db),
        "clean_1000_total": len(clean_rows),
        "clean_1000_added_unique": len(added_entries),
        "clean_1000_enriched_existing": enriched_existing,
        "canonical_protocol_anchors_added": len(anchor_entries),
        "quartus_verified_new_anchors": q_anchors,
        "skipped_unverified": skipped_unverified,
        "skipped_parse": skipped_parse,
        "lora_supplement_rows": len(lora_rows),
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
    p = argparse.ArgumentParser(description="Ingest dataset_1000_clean into VerilogDB.")
    p.add_argument("--clean", type=Path, default=Path(r"d:\download\dataset_1000_clean.json"))
    p.add_argument("--meta", type=Path, default=Path(r"d:\download\dataset_1000_clean_meta.json"))
    p.add_argument("--verif", type=Path, default=Path(r"d:\download\dataset_1000_clean_verification.json"))
    out_stats = ingest(p.parse_args().clean, p.parse_args().meta, p.parse_args().verif)
    print(json.dumps(out_stats, ensure_ascii=False, indent=2))
