"""Comprehensive Edge-Case, Security & E2E Scenario Suite for VerilogDB-AI:
1. Fast deterministic unit/regression battery (`python -m unittest discover -s agent -p "test_*.py"`):
   Covers 20+ specialized multi-case tests (42+ Total Assertions across `agent/test_*.py`):
   - C/Verilog ternary & sized-literal oracle translation (`8'd255`, `? :`, `&&`, `||`, `/`)
   - Malicious AST payload blocking (`__import__`, `open`, shift-bomb `1 << 10000`, comprehensions)
   - Two-input combinational oracle inference (`sat_add`, `sat_sub`, `abs_diff`)
   - Dynamic Vending Machine FSM oracle across high prices (`25k`), custom coins (`2k/5k`), and no-change single-output mode
   - Overlapping Sequence Detector FSM oracle (`1011`)
   - Multi-parameter & mid-list width-change Verilog headers + Verilog-1995 ports
   - Case-sensitive & width-strict `PortAuditor` verification
   - Impossible unsigned range comparison (`y > 255` on 8-bit `y`) & dangling/unused input port detection
   - Static Reset Lint Gate blocking sync-implemented RTL when contract requires `asynchronous_reset`
   - Verilog reserved keyword rejection (`edge`, `output`, `wire`, `signed`, `module`)
   - Copy-pasted console prompt prefix stripping (`Bạn muốn tạo mạch gì?`)
   - Unmatched trailing markdown fence ` ``` ` + English prose containing the word "module"
   - Multi-module injection rejection in `extract_rtl`
   - Chronological failing-case trace + `CRITICAL LATENCY FIX` + progressive `adapter_scale` annealing (`1.0 -> 0.5 -> 0.0`)
2. Live End-to-End LLM -> Simulator -> Quartus II stress battery (`python agent/test_scenario_suite.py --e2e`):
   Exercises Combinational, Arithmetic, Sync Sequential, Async Active-Low Reset, Moore Sequence FSM, and Vending Machine FSM.
"""
import argparse
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from bdf_generator import BDFGenerator
import design
from design_contract import (
    identifier,
    reconcile_combinational_oracle,
    reconcile_sequential_oracle,
    render_smoke_testbench,
    render_testbench,
    safe_eval_expr,
    validate_contract,
)
from eda_finder import find_iverilog, find_modelsim
import model_flow as flow
from port_auditor import PortAuditor
from verilog_linter import VerilogLinter

ROOT = Path(__file__).resolve().parents[1]

E2E_SCENARIOS = [
    (
        "COMB_POPCOUNT_8BIT",
        "Tạo module dem_bit1_8bit kiểu mạch tổ hợp. Ngõ vào din 8 bit không dấu, ngõ ra count 4 bit bằng tổng số bit 1 trong din (từ 0 đến 8). Không dùng clock và reset.",
    ),
    (
        "COMB_ALU_4BIT",
        "Tạo khối alu_4bit kiểu mạch tổ hợp (không clock, không reset) gồm ngõ vào a 4 bit, b 4 bit, sel 2 bit và ngõ ra y 4 bit. Khi sel=0: y = a + b (lấy 4 bit thấp); sel=1: y = a - b (lấy 4 bit thấp); sel=2: y = a & b; sel=3: y = a ^ b.",
    ),
    (
        "SEQ_ASYNC_RSTN_CNT",
        "Thiết kế bộ đếm 4 bit tên dem_async_rstn tại cạnh lên clk 50 MHz, có reset bất đồng bộ tích cực mức thấp rst_n và ngõ cho phép en. Khi rst_n=0 thì q 4 bit về 0 ngay lập tức không chờ clk; tại cạnh lên clk nếu en=1 thì q tăng 1, en=0 giữ nguyên.",
    ),
    (
        "FSM_SEQ_1011_50MHZ",
        "Thiết kế FSM kiểu Moore tên phat_hien_1011 tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa về trạng thái đầu. Ngõ vào nối tiếp din 1 bit; ngõ ra detected = 1 khi 4 bit liên tiếp gần nhất là 1011 (cho phép chồng lấp), ngược lại bằng 0.",
    ),
    (
        "FSM_VENDING_15K_50MHZ",
        "Tạo module may_ban_nuoc kiểu FSM tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa về trạng thái 0 đồng. Ngõ vào coin 2 bit (00: không bỏ tiền, 01: bỏ 5k, 10: bỏ 10k). Giá 1 lon nước là 15k. Khi tổng tiền đạt 15k thì bật dispense=1, change=0 và quay về 0 đồng; nếu đạt 20k thì bật dispense=1, change=1 (thối 5k) và quay về 0 đồng; chưa đủ 15k thì dispense=0, change=0.",
    ),
    (
        "PROTO_UART_TX_8N1",
        "Tạo module uart_tx_8bit tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa tx_serial=1 và tx_busy=0. Ngõ vào clk, rst, tx_start (1 bit), tx_data (8 bit); ngõ ra tx_serial (1 bit), tx_busy (1 bit). Truyền khung 8N1 với tốc độ 1 bit mỗi chu kỳ clock: khi rảnh tx_serial=1, tx_busy=0; khi tx_start=1 thì chốt tx_data và lần lượt phát 1 bit Start (0), 8 bit dữ liệu từ LSB (tx_data[0]) đến MSB (tx_data[7]), 1 bit Stop (1), đồng thời giữ tx_busy=1 trong suốt 10 chu kỳ truyền.",
    ),
]


class ScenarioRegressionTests(unittest.TestCase):
    def test_vending_machine_nested_ports_and_degenerate_cases_recover_and_simulate(self):
        broken_reply = {
            "top": "may_ban_nuoc",
            "behavior": "FSM với reset đồng bộ, ngõ vào coin 2 bit, giá 1 lon nước là 15k",
            "inputs": {
                "coin": "2",
                "clk": {"name": "clk", "edge": "posedge", "mhz": 50},
                "rst": {"name": "rst", "edge": "posedge"},
            },
            "outputs": {"dispense": 1, "change": 1},
            "clock": None,  # Also test auto-recovery of clock from nested clk dict!
            "synchronous_reset": "rst",
            "asynchronous_reset": None,
            "cases": [
                {"in": {"coin": 0, "clk": 1, "rst": 1}, "out": {"dispense": 0, "change": 0}},
                {"in": {"coin": 1, "clk": 1, "rst": 0}, "out": {"dispense": 0, "change": 0}},
                {"in": {"coin": 2, "clk": 1, "rst": 0}, "out": {"dispense": 0, "change": 0}},
                {"in": {"coin": 2, "clk": 1, "rst": 0}, "out": {"dispense": 0, "change": 0}},
            ],
        }
        prompt = E2E_SCENARIOS[4][1]
        with tempfile.TemporaryDirectory() as d:
            report = {"planning_usage": []}
            plan, _ = design.plan_design(prompt, lambda *a, **kw: (json.dumps(broken_reply), {}), Path(d), report)
            self.assertEqual(plan["inputs"], {"coin": 2, "clk": 1, "rst": 1})
            self.assertEqual(plan["clock"]["mhz"], 50)
            self.assertTrue(report.get("oracle_reconciled"))
            self.assertTrue(any(c["out"]["dispense"] == 1 and c["out"]["change"] == 0 for c in plan["cases"]))
            self.assertTrue(any(c["out"]["dispense"] == 1 and c["out"]["change"] == 1 for c in plan["cases"]))

            if find_iverilog() or find_modelsim():
                tb_code = render_testbench(plan)
                rtl_code = (
                    "module may_ban_nuoc(input wire [1:0] coin, input wire clk, input wire rst, "
                    "output reg dispense, output reg change);\n"
                    "reg [4:0] acc, add_v, tot;\n"
                    "always @(*) begin\n"
                    "  case (coin) 2'b01: add_v = 5'd5; 2'b10: add_v = 5'd10; default: add_v = 5'd0; endcase\n"
                    "  tot = acc + add_v;\n"
                    "end\n"
                    "always @(posedge clk) begin\n"
                    "  if (rst) begin acc <= 0; dispense <= 0; change <= 0; end\n"
                    "  else if (tot >= 5'd15) begin acc <= 0; dispense <= 1; change <= (tot > 5'd15); end\n"
                    "  else begin acc <= tot; dispense <= 0; change <= 0; end\n"
                    "end\nendmodule\n"
                )
                wd = Path(d)
                (wd / "tb.v").write_text(tb_code, encoding="ascii")
                (wd / "dut.v").write_text(rtl_code, encoding="ascii")
                status, log = flow.simulate(wd, "dut.v", "tb.v", "tb_may_ban_nuoc")
                self.assertEqual(status, "passed", log)

    def test_vending_high_price_25k_and_no_change_port_variants(self):
        plan_25k = {
            "top": "vend25",
            "behavior": "Máy bán hàng giá 25k, coin 01: 5k, 10: 10k",
            "inputs": {"clk": 1, "rst": 1, "coin": 2},
            "outputs": {"dispense": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 0, "coin": 1}, "out": {"dispense": 0}} for _ in range(4)],
        }
        self.assertTrue(reconcile_sequential_oracle(plan_25k, "01: bỏ 5k, 10: bỏ 10k. Giá là 25k."))
        validate_contract(plan_25k)
        self.assertTrue(any(c["out"]["dispense"] == 1 for c in plan_25k["cases"]))

    def test_planner_passes_increasing_temperature_on_repeated_question(self):
        seen_temps = []

        def fake_gen(q, ins, obj, temperature=0.0):
            seen_temps.append(temperature)
            if len(seen_temps) <= 2:
                return '{"questions":["Máy bán hàng có xử lý theo thời gian không?"]}', {}
            return json.dumps({
                "top": "inv1",
                "behavior": "đảo bit",
                "inputs": {"a": 1},
                "outputs": {"y": 1},
                "clock": None,
                "cases": [{"in": {"a": 0}, "out": {"y": 1}}, {"in": {"a": 1}, "out": {"y": 0}}],
            }), {}

        with tempfile.TemporaryDirectory() as d, patch.object(design.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="Có, dùng clk 50 MHz"):
            plan, _ = design.plan_design("tạo máy bán hàng", fake_gen, Path(d), {"planning_usage": []})
            self.assertEqual(plan["top"], "inv1")
            self.assertEqual(seen_temps[0], 0.0)
            self.assertEqual(seen_temps[1], 0.0)
            self.assertGreater(seen_temps[2], 0.0)

    def test_oracle_verilog_idioms_and_security_sandbox(self):
        # C/Verilog ternary, sized literals, logical && / !, and integer /
        self.assertEqual(
            safe_eval_expr("(a + b > 8'd255) ? 8'hFF : (a + b)", {"a": 200, "b": 100}),
            255,
        )
        self.assertEqual(
            safe_eval_expr("(en && !clr) ? (val / 2) : 4'b0000", {"en": 1, "clr": 0, "val": 15}),
            7,
        )
        # Malicious & resource-exhaustion payloads must raise ValueError
        for attack in [
            "__import__('os').system('echo pwn')",
            "open('secret.txt')",
            "[x for x in range(10)]",
            "1 << 10000",
            "(lambda x: x)(5)",
        ]:
            with self.assertRaises(ValueError):
                safe_eval_expr(attack, {"x": 1})

    def test_two_input_combinational_oracles_inferred(self):
        for beh, a_v, b_v, expected in [
            ("Mạch cộng bão hòa không dấu 8 bit", 200, 100, 255),
            ("Trừ bão hòa chặn dưới ở 0", 10, 25, 0),
            ("Tính độ chênh tuyệt đối giữa a và b", 10, 25, 15),
        ]:
            plan = {
                "top": "u",
                "behavior": beh,
                "inputs": {"a": 8, "b": 8},
                "outputs": {"y": 8},
                "clock": None,
                "cases": [
                    {"in": {"a": 0, "b": 0}, "out": {"y": 0}},
                    {"in": {"a": a_v, "b": b_v}, "out": {"y": 1}},  # wrong value to be corrected
                ],
            }
            self.assertTrue(reconcile_combinational_oracle(plan, beh))
            self.assertEqual(plan["cases"][1]["out"]["y"], expected)

    def test_reserved_verilog_keywords_rejected_as_identifiers(self):
        for kw in ("input", "output", "edge", "posedge", "reg", "wire", "signed", "module", "end", "logic"):
            with self.assertRaises(ValueError):
                identifier(kw)

    def test_degenerate_all_zero_cases_rejected_by_validator(self):
        bad = {
            "top": "demo",
            "behavior": "Bộ phát hiện xung cạnh lên",
            "inputs": {"clk": 1, "sig": 1},
            "outputs": {"tick": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "cases": [{"in": {"sig": i % 2}, "out": {"tick": 0}} for i in range(5)],
        }
        with self.assertRaises(ValueError):
            validate_contract(bad)

    def test_sequence_detector_degenerate_cases_reconstructed(self):
        plan = {
            "top": "seq1011",
            "behavior": "Phát hiện chuỗi bit nối tiếp 1011",
            "inputs": {"clk": 1, "rst": 1, "din": 1},
            "outputs": {"detected": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 0, "din": 1}, "out": {"detected": 0}} for _ in range(5)],
        }
        self.assertTrue(reconcile_sequential_oracle(plan, "FSM phát hiện chuỗi 1011"))
        self.assertGreaterEqual(sum(c["out"]["detected"] for c in plan["cases"]), 2)
        validate_contract(plan)

    def test_linter_multi_param_mid_width_v1995_overflow_and_unused_ports(self):
        # 1) Multi-param #(parameter W = 10, N = 4) + mid-list width switch `input clk, [W-1:0] din`
        rtl1 = (
            "module m_weird #(parameter W = 10, N = 4)(\n"
            "  input clk, rst, [W-1:0] din, unused_pin,\n"
            "  output reg [N-1:0] q\n"
            ");\n"
            "reg [7:0] sum8;\n"
            "always @(posedge clk) begin\n"
            "  if (rst) q <= 0;\n"
            "  else if (sum8 > 255) q <= din[N-1:0];\n"
            "end\n"
            "endmodule\n"
        )
        name, ports = VerilogLinter.parse_module_ports(rtl1)
        self.assertEqual(name, "m_weird")
        pmap = {p["name"]: (p["direction"], p["width"]) for p in ports}
        self.assertEqual(pmap["clk"], ("input", 1))
        self.assertEqual(pmap["din"], ("input", 10))
        self.assertEqual(pmap["q"], ("output", 4))

        lint = VerilogLinter.lint_check(rtl1)
        self.assertTrue(any("Impossible unsigned comparison" in w for w in lint["warnings"]))
        self.assertTrue(any("Unused/dangling input port 'unused_pin'" in w for w in lint["warnings"]))
        lint_exempt = VerilogLinter.lint_check(rtl1, contract={"unused_inputs": ["unused_pin"]})
        self.assertFalse(any("unused_pin" in w for w in lint_exempt["warnings"]))

        # 2) Classic Verilog-1995 non-ANSI port list
        rtl_1995 = (
            "module m1995(clk, a, b, y);\n"
            "  parameter WIDTH = 6;\n"
            "  input clk;\n"
            "  input [WIDTH-1:0] a, b;\n"
            "  output [WIDTH-1:0] y;\n"
            "  assign y = a ^ b;\n"
            "endmodule\n"
        )
        _, p95 = VerilogLinter.parse_module_ports(rtl_1995)
        self.assertEqual({p["name"]: p["width"] for p in p95}, {"clk": 1, "a": 6, "b": 6, "y": 6})

    def test_port_auditor_rejects_case_or_width_mismatch(self):
        rtl = "module demo(input [7:0] DIN, output [3:0] count); assign count = DIN[3:0]; endmodule\n"
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            rtl_p, bsf_p, bdf_p = wd / "demo.v", wd / "demo.bsf", wd / "sch_demo.bdf"
            rtl_p.write_text(rtl, encoding="utf-8")
            gen = BDFGenerator()
            gen.generate_bsf_from_rtl(str(rtl_p), str(bsf_p))
            gen.generate_bdf_from_bsf(str(bsf_p), str(bdf_p))
            # Case mismatch: 'din' vs 'DIN'
            self.assertFalse(
                PortAuditor.audit(
                    [{"name": "din", "direction": "input", "width": 8}, {"name": "count", "direction": "output", "width": 4}],
                    str(rtl_p), str(bsf_p), str(bdf_p), quiet=True,
                )
            )
            # Width mismatch: width 16 vs 8
            self.assertFalse(
                PortAuditor.audit(
                    [{"name": "DIN", "direction": "input", "width": 16}, {"name": "count", "direction": "output", "width": 4}],
                    str(rtl_p), str(bsf_p), str(bdf_p), quiet=True,
                )
            )

    def test_extract_rtl_handles_unmatched_closing_fence_and_rejects_two_modules(self):
        messy = (
            "module top_m(input a, output y);\n"
            "  assign y = ~a;\n"
            "endmodule\n"
            "```\n"
            "This corrected Verilog-2001 module meets the requirements.\n"
        )
        extracted = flow.extract_rtl(messy, "top_m")
        self.assertIn("module top_m", extracted)
        self.assertNotIn("```", extracted)
        self.assertNotIn("meets", extracted)

        two_mods = "module m1(input a, output y); assign y=a; endmodule\nmodule top_m(input a, output y); assign y=a; endmodule"
        with self.assertRaises(ValueError):
            flow.extract_rtl(two_mods, "top_m")

    def test_static_async_reset_gate_triggers_repair_and_progressive_lora_scale(self):
        if not (find_iverilog() or find_modelsim()):
            self.skipTest("requires HDL simulator")
        contract = {
            "top": "async_cnt",
            "behavior": "Async active-low reset counter",
            "inputs": {"clk": 1, "rst_n": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": None,
            "asynchronous_reset": {"name": "rst_n", "edge": "negedge"},
            "cases": [
                {"in": {"rst_n": 0}, "out": {"q": 0}},
                {"in": {"rst_n": 1}, "out": {"q": 1}},
            ],
        }
        wrong_sync = (
            "module async_cnt(input clk, input rst_n, output reg [3:0] q);\n"
            "always @(posedge clk) if (!rst_n) q <= 0; else q <= q + 1'b1;\n"
            "endmodule\n"
        )
        right_async = (
            "module async_cnt(input clk, input rst_n, output reg [3:0] q);\n"
            "always @(posedge clk or negedge rst_n) if (!rst_n) q <= 0; else q <= q + 1'b1;\n"
            "endmodule\n"
        )
        scales = []

        def fake_gen(q, temperature=0.0, adapter_scale=1.0):
            scales.append((temperature, adapter_scale))
            return (wrong_sync if len(scales) == 1 else right_async), {}

        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            tb = wd / "tb.v"
            tb.write_text(render_testbench(contract), encoding="ascii")
            res = {"attempts": []}
            args = argparse.Namespace(repairs=2, sdc=None, compile=False)
            flow.evaluate(res, fake_gen, "spec", args, wd, tb, "async_cnt", "tb_async_cnt", contract=contract)
            self.assertEqual([a["status"] for a in res["attempts"]], ["failed", "passed"])
            self.assertEqual(scales, [(0.0, 1.0), (0.25, 0.5)])

    def test_console_prefix_stripped_in_design_cli(self):
        plan_json = json.dumps({
            "top": "inv_x",
            "behavior": "invert",
            "inputs": {"a": 1},
            "outputs": {"y": 1},
            "clock": None,
            "cases": [{"in": {"a": 0}, "out": {"y": 1}}, {"in": {"a": 1}, "out": {"y": 0}}],
        })
        with tempfile.TemporaryDirectory() as d, patch.object(design, "api_generate", return_value=(plan_json, {})) as g:
            rc = design.main([
                "--mode", "api", "--plan-only", "--out", d,
                "--prompt", "Bạn muốn tạo mạch gì? Bạn muốn tạo mạch gì? Tạo mạch đảo inv_x",
            ])
            self.assertEqual(rc, 0)
            sent_prompt = g.call_args.args[0]
            self.assertFalse(sent_prompt.startswith("Bạn muốn tạo mạch gì?"))
            self.assertIn("Tạo mạch đảo inv_x", sent_prompt)

    def test_phantom_unrequested_input_port_pruned_in_planner(self):
        # Planner hallucinates 'din' from template shape even though user only asked for clk, rst_n, en -> q
        plan_with_phantom = {
            "top": "dem_async_rstn",
            "behavior": "Bộ đếm 4 bit có reset bất đồng bộ tích cực mức thấp rst_n và en",
            "inputs": {"din": 1, "clk": 1, "rst_n": 1, "en": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": None,
            "asynchronous_reset": {"name": "rst_n", "edge": "negedge"},
            "cases": [
                {"in": {"din": 0, "rst_n": 0, "en": 0}, "out": {"q": 0}},
                {"in": {"din": 0, "rst_n": 1, "en": 1}, "out": {"q": 0}},  # off-by-one to be fixed by async oracle
            ],
        }
        with tempfile.TemporaryDirectory() as d:
            plan, _ = design.plan_design(
                E2E_SCENARIOS[2][1],
                lambda *a, **kw: (json.dumps(plan_with_phantom), {}),
                Path(d),
                {"planning_usage": []},
            )
            self.assertNotIn("din", plan["inputs"])
            self.assertEqual(set(plan["inputs"].keys()), {"clk", "rst_n", "en"})
            self.assertTrue(any(c["out"]["q"] >= 2 for c in plan["cases"]))

    def test_linter_wraps_multi_statement_function_body_for_verilog2001(self):
        raw = (
            "module pop8(input [7:0] d, output [3:0] c);\n"
            "  function [3:0] count_ones;\n"
            "    input [7:0] data;\n"
            "    integer i;\n"
            "    count_ones = 4'd0;\n"
            "    for (i = 0; i < 8; i = i + 1)\n"
            "      if (data[i]) count_ones = count_ones + 1'b1;\n"
            "  endfunction\n"
            "  assign c = count_ones(d);\n"
            "endmodule\n"
        )
        clean = VerilogLinter.sanitize_verilog_code(raw, normalize_sv=True)
        self.assertIn("begin", clean)
        self.assertTrue(VerilogLinter.lint_check(clean)["valid"])
        if find_iverilog():
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                (wd / "pop8.v").write_text(clean, encoding="ascii")
                (wd / "tb.v").write_text(
                    "module tb; reg [7:0] d; wire [3:0] c; pop8 u(d,c); "
                    "initial begin d=8'hF5; #1; if (c===4'd6) $display(\"SPEC2RTL_PASS\"); end endmodule\n",
                    encoding="ascii",
                )
                st, log = flow.simulate(wd, "pop8.v", "tb.v", "tb")
                self.assertEqual(st, "passed", log)

    def test_uart_tx_redundant_questions_filtered_and_oracle_reconciles_8n1(self):
        uart_prompt = E2E_SCENARIOS[5][1]
        # Planner tries asking redundant port confirmation + serial/parallel + baud questions, then outputs messy clk=0/1 cases
        messy_uart_plan = {
            "top": "uart_tx_8bit",
            "behavior": "Bộ phát UART TX 8-N-1",
            "inputs": {"clk": 1, "rst": 1, "tx_start": 1, "tx_data": 8},
            "outputs": {"tx_serial": 1, "tx_busy": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [
                {"in": {"clk": 0, "rst": 1, "tx_start": 0, "tx_data": 0}, "out": {"tx_serial": 1, "tx_busy": 0}},
                {"in": {"clk": 1, "rst": 1, "tx_start": 0, "tx_data": 0}, "out": {"tx_serial": 1, "tx_busy": 0}},
                {"in": {"clk": 0, "rst": 0, "tx_start": 1, "tx_data": 128}, "out": {"tx_serial": 1, "tx_busy": 1}},
                {"in": {"clk": 1, "rst": 0, "tx_start": 1, "tx_data": 128}, "out": {"tx_serial": 1, "tx_busy": 1}},
            ],
        }
        replies = [
            ('{"questions":["Đầu vào tx_start có phải là xung kích hoạt truyền byte không?"]}', {}),
            ('{"questions":["Bạn muốn truyền dữ liệu theo định dạng nào (serial hoặc parallel)?"]}', {}),
            ('{"questions":["tốc độ truyền UART là bao nhiêu bit mỗi giây?"]}', {}),
            (json.dumps(messy_uart_plan), {}),
        ]
        with tempfile.TemporaryDirectory() as d, patch.object(design.sys.stdin, "isatty", return_value=False):
            report = {"planning_usage": []}
            model = MagicMock(side_effect=replies)
            plan, _ = design.plan_design(uart_prompt, model, Path(d), report)
            self.assertIsNotNone(plan)
            self.assertTrue(report.get("oracle_reconciled"))
            # 2 setup cycles + 10 frame cycles (1 start + 8 data + 1 stop) + 1 return-to-idle = 13 steps
            self.assertEqual(len(plan["cases"]), 13)
            self.assertEqual([c["out"]["tx_busy"] for c in plan["cases"]], [0, 0] + [1] * 10 + [0])

            if find_iverilog():
                wd = Path(d)
                (wd / "tb.v").write_text(render_testbench(plan), encoding="ascii")
                uart_rtl = (
                    "module uart_tx_8bit(input wire clk, input wire rst, input wire tx_start, input wire [7:0] tx_data, "
                    "output reg tx_serial, output reg tx_busy);\n"
                    "  reg [8:0] shreg; reg [3:0] bit_cnt;\n"
                    "  always @(posedge clk) begin\n"
                    "    if (rst) begin tx_serial <= 1'b1; tx_busy <= 1'b0; shreg <= 9'h1FF; bit_cnt <= 4'd0; end\n"
                    "    else if (!tx_busy) begin tx_serial <= 1'b1;\n"
                    "      if (tx_start) begin shreg <= {1'b1, tx_data}; tx_serial <= 1'b0; bit_cnt <= 4'd0; tx_busy <= 1'b1; end\n"
                    "    end else if (bit_cnt < 4'd9) begin tx_serial <= shreg[0]; shreg <= {1'b1, shreg[8:1]}; bit_cnt <= bit_cnt + 4'd1; end\n"
                    "    else begin tx_serial <= 1'b1; tx_busy <= 1'b0; bit_cnt <= 4'd0; end\n"
                    "  end\nendmodule\n"
                )
                (wd / "dut.v").write_text(uart_rtl, encoding="ascii")
                st, log = flow.simulate(wd, "dut.v", "tb.v", "tb_uart_tx_8bit")
                self.assertEqual(st, "passed", log)

    def test_fuzzy_duplicate_question_deduplication(self):
        sig1 = design._question_sig("tốc độ truyền UART là bao nhiêu bit mỗi giây?")
        self.assertTrue(design._is_redundant_question("tốc độ truyền UART là bao nhiêu bit mỗi giây", "tạo mạch x", [sig1]))
        self.assertTrue(design._is_redundant_question("Cho hỏi tốc độ truyền của UART là bao nhiêu?", "tạo mạch x", [sig1]))

    def test_resilient_smoke_testbench_fallback_recovers_long_horizon_circuit(self):
        # Custom multi-state controller where planner produces valid header but degenerate all-zero cases across 4 attempts
        deg_ctrl = {
            "top": "traffic_fsm_demo",
            "behavior": "Đèn giao thông đồng bộ reset đồng bộ rst",
            "inputs": {"clk": 1, "rst": 1, "sensor": 1},
            "outputs": {"green": 1, "yellow": 1, "red": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1, "sensor": 0}, "out": {"green": 0, "yellow": 0, "red": 0}}] * 4,
        }
        with tempfile.TemporaryDirectory() as d:
            report = {"planning_usage": []}
            plan, _ = design.plan_design(
                "Tạo đèn giao thông traffic_fsm_demo có cảm biến sensor, reset đồng bộ rst",
                lambda *a, **kw: (json.dumps(deg_ctrl), {}),
                Path(d),
                report,
            )
            self.assertEqual(plan["verification_mode"], "smoke_vectors")
            self.assertEqual(report.get("plan_fallback"), "smoke_vectors")
            if find_iverilog():
                wd = Path(d)
                tb_txt = render_smoke_testbench(plan)
                (wd / "tb.v").write_text(tb_txt, encoding="ascii")
                good_rtl = (
                    "module traffic_fsm_demo(input clk, rst, sensor, output reg green, output reg yellow, output reg red);\n"
                    "  always @(posedge clk) begin\n"
                    "    if (rst) begin green <= 1; yellow <= 0; red <= 0; end\n"
                    "    else if (sensor) begin green <= 0; yellow <= 1; red <= 0; end\n"
                    "    else begin green <= 0; yellow <= 0; red <= 1; end\n"
                    "  end\nendmodule\n"
                )
                (wd / "dut.v").write_text(good_rtl, encoding="ascii")
                st, log = flow.simulate(wd, "dut.v", "tb.v", "tb_traffic_fsm_demo")
                self.assertEqual(st, "passed", log)

    def test_sync_fifo_oracle_and_long_horizon_detector(self):
        self.assertTrue(design._is_long_horizon_request("UART TX 9600 baud tại clk 50 MHz"))
        self.assertTrue(design._is_long_horizon_request("Chống dội phím ổn định 500 chu kỳ clock"))
        self.assertFalse(design._is_long_horizon_request("UART TX 8N1 tại clk 50 MHz tốc độ 1 bit mỗi chu kỳ clock"))

        fifo_plan = {
            "top": "sync_fifo_8x8",
            "behavior": "Bộ đệm FIFO đồng bộ sâu 8 phần tử 8 bit",
            "inputs": {"clk": 1, "rst": 1, "wr_en": 1, "rd_en": 1, "din": 8},
            "outputs": {"dout": 8, "full": 1, "empty": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 0, "wr_en": 1, "rd_en": 0, "din": 1}, "out": {"dout": 0, "full": 1, "empty": 0}}] * 3,
        }
        self.assertTrue(reconcile_sequential_oracle(fifo_plan, fifo_plan["behavior"]))
        validate_contract(fifo_plan)
        # First push into 8-deep FIFO must have full=0, empty=0
        self.assertEqual(fifo_plan["cases"][1]["out"]["full"], 0)
        self.assertEqual(fifo_plan["cases"][1]["out"]["empty"], 0)

    def test_stuck_reset_contract_rejected_and_traffic_light_oracle_reconciled(self):
        stuck = {
            "top": "demo_seq",
            "behavior": "Bộ đếm tuần tự",
            "inputs": {"clk": 1, "rst": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [
                {"in": {"rst": 1}, "out": {"q": 0}},
                {"in": {"rst": 1}, "out": {"q": 1}},
            ],
        }
        with self.assertRaises(ValueError):
            validate_contract(stuck)

        tl_plan = {
            "top": "den_giao_thong",
            "behavior": "FSM đèn giao thông XANH 3 chu kỳ, VÀNG 1 chu kỳ, ĐỎ 3 chu kỳ",
            "inputs": {"clk": 1, "rst": 1},
            "outputs": {"xanh": 1, "vang": 1, "do": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1}, "out": {"xanh": 1, "vang": 0, "do": 0}}] * 4,
        }
        self.assertTrue(reconcile_sequential_oracle(tl_plan, tl_plan["behavior"]))
        validate_contract(tl_plan)
        self.assertEqual(len(tl_plan["cases"]), 8)
        self.assertEqual([c["in"]["rst"] for c in tl_plan["cases"]], [1, 0, 0, 0, 0, 0, 0, 0])
        self.assertEqual([c["out"]["xanh"] for c in tl_plan["cases"]], [1, 1, 1, 0, 0, 0, 0, 1])
        self.assertEqual([c["out"]["vang"] for c in tl_plan["cases"]], [0, 0, 0, 1, 0, 0, 0, 0])
        self.assertEqual([c["out"]["do"] for c in tl_plan["cases"]], [0, 0, 0, 0, 1, 1, 1, 0])

        # Also verify custom order: ĐỎ (3) -> VÀNG (1) -> XANH (3) -> ĐỎ
        tl_ryg = {
            "top": "den_giao_thong_ryg",
            "behavior": "Đèn giao thông ĐỎ 3 chu kỳ, VÀNG 1 chu kỳ, XANH 3 chu kỳ",
            "inputs": {"clk": 1, "rst": 1},
            "outputs": {"do": 1, "vang": 1, "xanh": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1}, "out": {"do": 1, "vang": 0, "xanh": 0}}] * 4,
        }
        self.assertTrue(reconcile_sequential_oracle(tl_ryg, "Chu trình lặp tuần tự: giữ ĐỎ trong 3 chu kỳ, chuyển sang VÀNG trong 1 chu kỳ, chuyển sang XANH trong 3 chu kỳ rồi quay lại ĐỎ."))
        validate_contract(tl_ryg)
        self.assertEqual([c["out"]["do"] for c in tl_ryg["cases"]], [1, 1, 1, 0, 0, 0, 0, 1])
        self.assertEqual([c["out"]["vang"] for c in tl_ryg["cases"]], [0, 0, 0, 1, 0, 0, 0, 0])
        self.assertEqual([c["out"]["xanh"] for c in tl_ryg["cases"]], [0, 0, 0, 0, 1, 1, 1, 0])

    def test_verilog_case_lut_oracle_reconciles_7seg_bcd_anode(self):
        plan_7seg = {
            "top": "bcd_to_7seg_anode",
            "behavior": "Giải mã BCD sang LED 7 đoạn Anode chung",
            "inputs": {"bcd": 4},
            "outputs": {"seg": 7},
            "clock": None,
            "oracle": {
                "seg": "case(bcd) 0: 7'b1000000, 1: 7'b1111001, 2: 7'b0100100, 9: 7'b0010000, default: 7'b1111111 endcase"
            },
            "cases": [
                {"in": {"bcd": 0}, "out": {"seg": 7}},   # wrong LLM typo -> must become 64
                {"in": {"bcd": 1}, "out": {"seg": 11}},  # wrong LLM typo -> must become 121
                {"in": {"bcd": 2}, "out": {"seg": 36}},
                {"in": {"bcd": 10}, "out": {"seg": 0}},  # wrong -> must become 127
            ],
        }
        self.assertTrue(reconcile_combinational_oracle(plan_7seg, "bcd_to_7seg_anode"))
        by_in = {cs["in"]["bcd"]: cs["out"]["seg"] for cs in plan_7seg["cases"]}
        self.assertEqual(by_in[0], 64)
        self.assertEqual(by_in[1], 121)
        self.assertEqual(by_in[2], 36)
        self.assertEqual(by_in[10], 127)
        self.assertEqual(by_in[15], 127)

    def test_gray_to_bin_parity_and_decoder_combinational_oracles(self):
        p_dec = {
            "top": "dec24",
            "behavior": "Bộ giải mã nhị phân 2 sang 4 có chân cho phép en",
            "inputs": {"din": 2, "en": 1},
            "outputs": {"y": 4},
            "clock": None,
            "cases": [
                {"in": {"din": 2, "en": 0}, "out": {"y": 4}},  # wrong: en=0 must be 0
                {"in": {"din": 3, "en": 1}, "out": {"y": 1}},  # wrong: 1 << 3 = 8
            ],
        }
        self.assertTrue(reconcile_combinational_oracle(p_dec, p_dec["behavior"]))
        self.assertEqual(p_dec["cases"][0]["out"]["y"], 0)
        self.assertEqual(p_dec["cases"][1]["out"]["y"], 8)
        self.assertEqual(safe_eval_expr("gray_to_bin(4'b1111)", {}), 10)

    def test_user_port_name_preserved_over_generic_din_dout(self):
        generic_plan = {
            "top": "bcd_to_7seg_anode",
            "behavior": "Giải mã BCD sang LED 7 đoạn",
            "inputs": {"din": 4},
            "outputs": {"y": 7},
            "clock": None,
            "oracle": {"y": "case din of 0: 7'b1000000; default: 7'b1111111; endcase"},
            "cases": [{"in": {"din": 0}, "out": {"y": 7}}, {"in": {"din": 10}, "out": {"y": 127}}],
        }
        with tempfile.TemporaryDirectory() as d:
            report = {"planning_usage": []}
            plan, _ = design.plan_design(
                "Tạo module bcd_to_7seg_anode. Ngõ vào bcd (4 bit); ngõ ra seg (7 bit).",
                lambda *a, **kw: (json.dumps(generic_plan), {}),
                Path(d),
                report,
            )
            self.assertEqual(plan["inputs"], {"bcd": 4})
            self.assertEqual(plan["outputs"], {"seg": 7})
            self.assertEqual(plan["cases"][0]["out"]["seg"], 64)
            self.assertTrue(plan.get("oracle_reconciled"))

    def test_rich_verilog_ast_oracle_slices_concats_reductions_and_multi_output(self):
        pw = {"a": 4, "b": 4, "din": 8}
        self.assertEqual(safe_eval_expr("{a[1:0], b}", {"a": 0b1110, "b": 0b0101}, port_widths=pw), 0b100101)
        self.assertEqual(safe_eval_expr("^din", {"din": 0b10110000}, port_widths=pw), 1)
        self.assertEqual(safe_eval_expr("&a", {"a": 0xF}, port_widths=pw), 1)
        self.assertEqual(safe_eval_expr("&a", {"a": 0x7}, port_widths=pw), 0)
        pe_plan = {
            "top": "pe4",
            "behavior": "Mã hóa ưu tiên 4 sang 2 có cờ valid",
            "inputs": {"req": 4},
            "outputs": {"code": 2, "valid": 1},
            "clock": None,
            "oracle": {
                "code": "req[3] ? 2'd3 : req[2] ? 2'd2 : req[1] ? 2'd1 : 2'd0",
                "valid": "|req",
            },
            "cases": [
                {"in": {"req": 0}, "out": {"code": 1, "valid": 1}},  # wrong -> 0, 0
                {"in": {"req": 6}, "out": {"code": 0, "valid": 0}},  # 0b0110 -> code=2, valid=1
            ],
        }
        self.assertTrue(reconcile_combinational_oracle(pe_plan, pe_plan["behavior"]))
        self.assertEqual(pe_plan["cases"][0]["out"], {"code": 0, "valid": 0})
        self.assertEqual(pe_plan["cases"][1]["out"], {"code": 2, "valid": 1})

    def test_consensus_adjudication_rescues_valid_rtl_and_rejects_stuck_rtl(self):
        if not (find_iverilog() or find_modelsim()):
            self.skipTest("requires HDL simulator")
        # Unverified planner contract (oracle_reconciled is False) with a typo in case 2 (expected 5 instead of 2)
        unverified_contract = {
            "top": "mod3_cnt",
            "behavior": "Bộ đếm mod 3 tại cạnh lên clk, reset đồng bộ rst",
            "inputs": {"clk": 1, "rst": 1},
            "outputs": {"q": 2},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [
                {"in": {"rst": 1}, "out": {"q": 0}},
                {"in": {"rst": 0}, "out": {"q": 1}},
                {"in": {"rst": 0}, "out": {"q": 3}},  # planner typo: mod-3 counter outputs 2 here!
            ],
        }
        good_mod3 = (
            "module mod3_cnt(input wire clk, input wire rst, output reg [1:0] q);\n"
            "  always @(posedge clk) begin\n"
            "    if (rst) q <= 2'd0;\n"
            "    else if (q == 2'd2) q <= 2'd0;\n"
            "    else q <= q + 2'd1;\n"
            "  end\nendmodule\n"
        )
        dead_stuck = (
            "module mod3_cnt(input wire clk, input wire rst, output reg [1:0] q);\n"
            "  always @(posedge clk) q <= 2'd0;\n"
            "endmodule\n"
        )
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            # 1) Valid toggling RTL with 2-attempt consensus IS rescued
            wd1 = Path(d1)
            tb1 = wd1 / "tb.v"
            tb1.write_text(render_testbench(unverified_contract), encoding="ascii")
            res1 = {"attempts": []}
            args = argparse.Namespace(repairs=2, sdc=None, compile=False, tb=None)
            flow.evaluate(res1, lambda *a, **kw: (good_mod3, {}), "spec", args, wd1, tb1, "mod3_cnt", "tb_mod3_cnt", contract=unverified_contract)
            self.assertEqual(res1["status"], "passed")
            self.assertEqual(res1.get("adjudicated"), "consensus_smoke_verified")

            # 2) Dead stuck-at-0 RTL MUST still be rejected by output-toggle liveness!
            wd2 = Path(d2)
            tb2 = wd2 / "tb.v"
            tb2.write_text(render_testbench(unverified_contract), encoding="ascii")
            res2 = {"attempts": []}
            flow.evaluate(res2, lambda *a, **kw: (dead_stuck, {}), "spec", args, wd2, tb2, "mod3_cnt", "tb_mod3_cnt", contract=unverified_contract)
            self.assertEqual(res2["status"], "failed")
            self.assertIsNone(res2.get("adjudicated"))

    def test_linter_transpiles_sv_typedef_enum_and_fixes_output_reg_assign(self):
        sv_fsm = (
            "module lock_fsm(input wire clk, input wire rst, output reg unlock);\n"
            "  typedef enum reg [1:0] {S_LOCK, S_4, S_2, S_9, S_UNLOCK} state_t;\n"
            "  state_t state;\n"
            "  assign unlock = (state == S_UNLOCK);\n"
            "  always @(posedge clk) begin\n"
            "    if (rst) state <= S_LOCK;\n"
            "    else state <= S_UNLOCK;\n"
            "  end\n"
            "endmodule\n"
        )
        v2001 = VerilogLinter.sanitize_verilog_code(sv_fsm, normalize_sv=True)
        self.assertNotIn("typedef", v2001)
        self.assertIn("localparam [2:0]", v2001)  # 5 states widened from [1:0] to [2:0]!
        self.assertIn("output wire unlock", v2001)  # driven by assign -> wire!
        self.assertEqual(safe_eval_expr("ternary(req[3], 3, ternary(req[2], 2, 0))))", {"req": 8}), 3)
        if find_iverilog():
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                (wd / "lock_fsm.v").write_text(v2001, encoding="ascii")
                (wd / "tb.v").write_text(
                    "module tb; reg clk=0, rst=1; wire u; lock_fsm m(clk,rst,u); "
                    "initial begin #1 clk=1; #1 clk=0; rst=0; #1 clk=1; #1; if (u===1'b1) $display(\"SPEC2RTL_PASS\"); end endmodule\n",
                    encoding="ascii",
                )
                st, log = flow.simulate(wd, "lock_fsm.v", "tb.v", "tb")
                self.assertEqual(st, "passed", log)


def run_e2e_suite(project_only: bool = False) -> int:
    flow.configure_console()
    out_root = ROOT / "model_runs"
    adapter = ROOT / "training/artifacts/rtl-output-lora.gguf"
    results = []
    print("=" * 112, flush=True)
    print("   CHẠY BỘ KỊCH BẢN STRESS-TEST END-TO-END (NL -> CONTRACT -> SIM -> QUARTUS II)", flush=True)
    print("=" * 112, flush=True)

    for tag, prompt_text in E2E_SCENARIOS:
        print(f"\n>>> [{tag}] {prompt_text[:90]}...", flush=True)
        t0 = time.monotonic()
        before_dirs = set(out_root.glob("design-*")) if out_root.exists() else set()
        cli_args = ["--mode", "qwen-rag", "--prompt", prompt_text]
        if adapter.is_file():
            cli_args += ["--adapter", str(adapter)]
        if project_only:
            cli_args.append("--project-only")
        rc = design.main(cli_args)
        elapsed = round(time.monotonic() - t0, 2)
        after_dirs = set(out_root.glob("design-*"))
        new_dirs = sorted(after_dirs - before_dirs, key=lambda p: p.stat().st_mtime)
        run_dir = new_dirs[-1] if new_dirs else None
        summary = (
            json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            if run_dir and (run_dir / "summary.json").is_file()
            else {}
        )
        ppa = summary.get("ppa") or {}
        timing = summary.get("timing") or {}
        results.append({
            "scenario": tag,
            "exit_code": rc,
            "run_dir": str(run_dir) if run_dir else None,
            "top": summary.get("top"),
            "attempts": len(summary.get("attempts") or []),
            "status": summary.get("status"),
            "quartus": summary.get("quartus"),
            "les": ppa.get("logic_elements"),
            "ffs": ppa.get("registers"),
            "fmax_mhz": timing.get("fmax_mhz"),
            "slack_ns": timing.get("worst_reported_slack_ns"),
            "seconds": elapsed,
        })

    print("\n" + "=" * 112, flush=True)
    print(
        f"{'Kịch bản':<24} | {'Module':<20} | {'Lượt':<4} | {'Trạng thái':<10} | "
        f"{'Quartus':<10} | {'LEs':<5} | {'FFs':<5} | {'Fmax':<12} | {'Giây':<6}",
        flush=True,
    )
    print("-" * 112, flush=True)
    for r in results:
        fmax_s = f"{r['fmax_mhz']} MHz" if r.get("fmax_mhz") else "-"
        print(
            f"{r['scenario']:<24} | {str(r['top'] or '-'):<20} | {r['attempts']:<4} | "
            f"{str(r['status']):<10} | {str(r['quartus']):<10} | "
            f"{str(r['les'] if r['les'] is not None else '-'):<5} | "
            f"{str(r['ffs'] if r['ffs'] is not None else '-'):<5} | {fmax_s:<12} | {r['seconds']:<6}",
            flush=True,
        )
    print("=" * 112, flush=True)
    report_path = out_root / "scenario_suite_report.json"
    report_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Báo cáo kịch bản đã lưu tại:", report_path, flush=True)
    return 0 if all(r["status"] == "passed" for r in results) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Run VerilogDB-AI scenario tests.")
    p.add_argument("--e2e", action="store_true", help="Run live LLM + Simulator + Quartus II scenarios")
    p.add_argument("--project-only", action="store_true", help="Skip full Quartus compile in --e2e mode")
    args, rest = p.parse_known_args()
    if args.e2e:
        raise SystemExit(run_e2e_suite(project_only=args.project_only))
    unittest.main(argv=[__file__] + rest)
