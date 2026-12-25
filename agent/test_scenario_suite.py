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
from knowledge_matcher import KnowledgeMatcher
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

    def test_vending_preset_price_15k_fsm_oracle_and_simulation(self):
        prompts = [
            "Thiết kế máy bán nước tự động (module vending_machine) dùng FSM 3 trạng thái case(state): S0 (0k), S5 (5k), S10 (10k); giá 15k (coin: 2'b00=0, 2'b01=5k, 2'b10=10k). Đầu vào: clk, rst (reset đồng bộ rst=1 đưa state về S0 và dispense=0, change=0), [1:0] coin. Đầu ra: dispense, change. Khi đang ở S5 và coin=10k hoặc ở S10 và coin=5k thì xuất dispense=1, change=0 trong 1 chu kỳ và về S0; khi ở S10 và coin=10k (tổng 20k) thì xuất dispense=1, change=1 trong 1 chu kỳ và về S0.",
            "Thiết kế máy bán nước tự động (module vending_machine) giá 15k (00=0, 01=5k, 10=10k). Đầu vào: clk, rst (reset đồng bộ = 1 đưa state và đầu ra về 0), [1:0] coin. Đầu ra: dispense, change. Khi tổng đủ 15k thì dispense=1 trong 1 chu kỳ; nếu dư 20k thì dispense=1 và change=1 rồi reset về 0.",
        ]
        fsm_rtl = """module vending_machine(
    input wire clk,
    input wire rst,
    input wire [1:0] coin,
    output reg dispense,
    output reg change
);
    localparam [1:0] S0 = 2'd0, S5 = 2'd1, S10 = 2'd2;
    reg [1:0] state;
    always @(posedge clk) begin
        if (rst) begin
            state <= S0;
            dispense <= 1'b0;
            change <= 1'b0;
        end else begin
            dispense <= 1'b0;
            change <= 1'b0;
            case (state)
                S0: case (coin)
                    2'b01: state <= S5;
                    2'b10: state <= S10;
                    default: state <= S0;
                endcase
                S5: case (coin)
                    2'b01: state <= S10;
                    2'b10: begin state <= S0; dispense <= 1'b1; change <= 1'b0; end
                    default: state <= S5;
                endcase
                S10: case (coin)
                    2'b01: begin state <= S0; dispense <= 1'b1; change <= 1'b0; end
                    2'b10: begin state <= S0; dispense <= 1'b1; change <= 1'b1; end
                    default: state <= S10;
                endcase
                default: state <= S0;
            endcase
        end
    end
endmodule
"""
        for prompt in prompts:
            plan = {
                "top": "vending_machine",
                "behavior": "Vending machine FSM",
                "inputs": {"clk": 1, "rst": 1, "coin": 2},
                "outputs": {"dispense": 1, "change": 1},
                "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
                "synchronous_reset": "rst",
                "cases": [],
            }
            self.assertTrue(reconcile_sequential_oracle(plan, prompt))
            validate_contract(plan)
            # After rst=1 (case 0), inserting a single 5k coin (case 1) must NOT dispense
            self.assertEqual(plan["cases"][1]["out"]["dispense"], 0)
            self.assertEqual(plan["cases"][1]["out"]["change"], 0)
            self.assertIn("case (state)", plan["behavior"])
            self.assertIn("S0, S5, S10", plan["behavior"])
            self.assertTrue(any(cs["out"]["dispense"] == 1 and cs["out"]["change"] == 0 for cs in plan["cases"]))
            self.assertTrue(any(cs["out"]["dispense"] == 1 and cs["out"]["change"] == 1 for cs in plan["cases"]))
            if find_iverilog() or find_modelsim():
                with tempfile.TemporaryDirectory() as d:
                    wd = Path(d)
                    (wd / "tb.v").write_text(render_testbench(plan), encoding="ascii")
                    (wd / "dut.v").write_text(fsm_rtl, encoding="ascii")
                    status, log = flow.simulate(wd, "dut.v", "tb.v", "tb_vending_machine")
                    self.assertEqual(status, "passed", log)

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

    def test_traffic_preset_number_before_color_and_reset_red(self):
        tl_prompt = (
            "Thiết kế bộ điều khiển đèn giao thông 1 chiều (module traffic_light) dùng FSM case(state), "
            "có clk 50 MHz, reset đồng bộ rst=1 về trạng thái ĐỎ (red=1, yellow=0, green=0). "
            "Đầu ra 1-bit: red, yellow, green. "
            "Chu trình lặp theo chu kỳ clock: 3 chu kỳ XANH -> 1 chu kỳ VÀNG -> 2 chu kỳ ĐỎ."
        )
        tl_plan = {
            "top": "traffic_light",
            "behavior": "Traffic light FSM",
            "inputs": {"clk": 1, "rst": 1},
            "outputs": {"red": 1, "yellow": 1, "green": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(tl_plan, tl_prompt))
        validate_contract(tl_plan)
        self.assertEqual(len(tl_plan["cases"]), 7)
        self.assertEqual(tl_plan["cases"][0]["out"], {"red": 1, "yellow": 0, "green": 0})
        seq = [
            "R" if cs["out"]["red"] else ("G" if cs["out"]["green"] else "Y")
            for cs in tl_plan["cases"]
        ]
        self.assertEqual(seq, ["R", "R", "G", "G", "G", "Y", "R"])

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

    def test_linter_rejects_multi_driver_duplicate_state_and_binary_overflow(self):
        buggy_lock = (
            "module bad_lock(input wire clk, input wire rst, output reg unlock);\n"
            "  parameter IDLE = 2'b00, W1 = 2'b01, W2 = 2'b10, W3 = 2'b11, UNLOCKED = 2'b11;\n"
            "  reg [1:0] state;\n"
            "  always @(posedge clk) begin\n"
            "    if (rst) begin state <= 2'b100; unlock <= 1'b0; end\n"
            "    else state <= UNLOCKED;\n"
            "  end\n"
            "  always @(posedge clk) begin\n"
            "    if (rst) unlock <= 1'b0;\n"
            "    else unlock <= (state == UNLOCKED);\n"
            "  end\n"
            "endmodule\n"
        )
        lint = VerilogLinter.lint_check(buggy_lock)
        self.assertFalse(lint["valid"])
        joined = "\n".join(lint["issues"])
        self.assertIn("Multiple always blocks", joined)
        self.assertIn("Duplicate FSM state encoding", joined)
        self.assertIn("2'b100 overflows 2-bit width", joined)

    def test_n_digit_password_lock_oracle_and_smoke_replay(self):
        plan_lock = {
            "top": "khoa_cua_4so",
            "behavior": "FSM khóa cửa mật khẩu 4 chữ số 1, 2, 3, 4",
            "inputs": {"clk": 1, "rst": 1, "key_valid": 1, "key_in": 4},
            "outputs": {"unlock": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1, "key_valid": 1, "key_in": 1}, "out": {"unlock": 0}}] * 4,
        }
        prompt = "Tạo module khoa_cua_4so kiểm tra 4 chữ số mật khẩu 1 -> 2 -> 3 -> 4, bật giữ unlock=1."
        self.assertTrue(reconcile_sequential_oracle(plan_lock, prompt))
        validate_contract(plan_lock)
        self.assertEqual(plan_lock["cases"][0]["in"]["rst"], 1)
        self.assertEqual(plan_lock["cases"][1]["in"]["rst"], 0)
        self.assertTrue(any(c["out"]["unlock"] == 1 for c in plan_lock["cases"]))
        if find_iverilog():
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                rtl = (
                    "module khoa_cua_4so(input wire clk, rst, key_valid, input wire [3:0] key_in, output reg unlock);\n"
                    "  localparam [2:0] S0=3'd0, S1=3'd1, S2=3'd2, S3=3'd3, SU=3'd4;\n"
                    "  reg [2:0] st;\n"
                    "  always @(posedge clk) begin\n"
                    "    if (rst) begin st <= S0; unlock <= 1'b0; end\n"
                    "    else if (st == SU) begin st <= SU; unlock <= 1'b1; end\n"
                    "    else if (key_valid) case (st)\n"
                    "      S0: st <= (key_in==4'd1) ? S1 : S0;\n"
                    "      S1: st <= (key_in==4'd2) ? S2 : S0;\n"
                    "      S2: st <= (key_in==4'd3) ? S3 : S0;\n"
                    "      S3: if (key_in==4'd4) begin st <= SU; unlock <= 1'b1; end else st <= S0;\n"
                    "      default: st <= S0;\n"
                    "    endcase\n"
                    "  end\nendmodule\n"
                )
                (wd / "dut.v").write_text(rtl, encoding="ascii")
                (wd / "tb.v").write_text(render_testbench(plan_lock), encoding="ascii")
                st1, log1 = flow.simulate(wd, "dut.v", "tb.v", "tb_khoa_cua_4so")
                self.assertEqual(st1, "passed", log1)
                (wd / "smoke.v").write_text(render_smoke_testbench(plan_lock, check_toggle=True), encoding="ascii")
                st2, log2 = flow.simulate(wd, "dut.v", "smoke.v", "tb_khoa_cua_4so")
                self.assertEqual(st2, "passed", log2)

    def test_button_debouncer_oracle_and_strict_one_cycle_pulse_rejection(self):
        prompt = (
            "Tạo module button_debouncer hoạt động tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa bộ đếm về 0, "
            "btn_clean=0 và btn_pressed_pulse=0. Ngõ vào: clk (1 bit), rst (1 bit), btn_in (1 bit); "
            "ngõ ra: btn_clean (1 bit), btn_pressed_pulse (1 bit). Khi rst=0: nếu btn_in khác với btn_clean thì tăng bộ đếm ổn định "
            "(dùng ngưỡng 4 chu kỳ liên tiếp, tức đạt giá trị 3); khi btn_in giữ khác btn_clean đủ 4 chu kỳ liên tiếp không đổi thì "
            "cập nhật btn_clean <= btn_in và đặt bộ đếm về 0; nếu quay lại bằng btn_clean trước khi đủ 4 chu kỳ (nhiễu rung) thì xóa "
            "bộ đếm về 0. Ngõ ra btn_pressed_pulse chỉ bằng 1 trong đúng 1 chu kỳ clk ngay tại cạnh lên clk mà btn_clean chuyển từ 0 lên 1."
        )
        plan_deb = {
            "top": "button_debouncer",
            "behavior": "Khử rung nút bấm",
            "inputs": {"clk": 1, "rst": 1, "btn_in": 1},
            "outputs": {"btn_clean": 1, "btn_pressed_pulse": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1, "btn_in": 0}, "out": {"btn_clean": 0, "btn_pressed_pulse": 0}}] * 3,
        }
        self.assertTrue(reconcile_sequential_oracle(plan_deb, prompt))
        validate_contract(plan_deb)
        outs = [c["out"] for c in plan_deb["cases"]]
        # Glitch rejected (indices 1..3 stay 0,0)
        self.assertEqual(outs[3], {"btn_clean": 0, "btn_pressed_pulse": 0})
        # 4th consecutive cycle of 1 -> clean=1, pulse=1; 5th cycle -> clean=1, pulse=0
        self.assertEqual(outs[6], {"btn_clean": 0, "btn_pressed_pulse": 0})
        self.assertEqual(outs[7], {"btn_clean": 1, "btn_pressed_pulse": 1})
        self.assertEqual(outs[8], {"btn_clean": 1, "btn_pressed_pulse": 0})
        # Bounce-down glitch rejected (indices 10..11 stay 1,0), then 4th consecutive 0 -> 0,0
        self.assertEqual(outs[11], {"btn_clean": 1, "btn_pressed_pulse": 0})
        self.assertEqual(outs[15], {"btn_clean": 0, "btn_pressed_pulse": 0})

        top_match, _, _, _ = KnowledgeMatcher().search(prompt, top_k=3, synchronous_reset=True, sequential=True)
        self.assertIsNotNone(top_match)
        self.assertEqual(top_match.get("id"), "vdb_core_button_debouncer_pulse")

        if find_iverilog():
            good_rtl = (
                "module button_debouncer(input wire clk, input wire rst, input wire btn_in, "
                "output reg btn_clean, output reg btn_pressed_pulse);\n"
                "  reg [1:0] cnt;\n"
                "  always @(posedge clk) begin\n"
                "    if (rst) begin cnt <= 2'd0; btn_clean <= 1'b0; btn_pressed_pulse <= 1'b0; end\n"
                "    else begin\n"
                "      btn_pressed_pulse <= 1'b0;\n"
                "      if (btn_in != btn_clean) begin\n"
                "        if (cnt == 2'd3) begin\n"
                "          btn_clean <= btn_in; cnt <= 2'd0;\n"
                "          if (btn_in == 1'b1 && btn_clean == 1'b0) btn_pressed_pulse <= 1'b1;\n"
                "        end else cnt <= cnt + 2'd1;\n"
                "      end else cnt <= 2'd0;\n"
                "    end\n"
                "  end\nendmodule\n"
            )
            buggy_attempt3 = (
                "module button_debouncer(input wire clk, input wire rst, input wire btn_in, "
                "output reg btn_clean, output reg btn_pressed_pulse);\n"
                "  reg [2:0] cnt; reg sync_0, sync_1;\n"
                "  always @(posedge clk) begin\n"
                "    if (rst) begin cnt<=0; sync_0<=0; sync_1<=0; btn_clean<=0; btn_pressed_pulse<=0; end\n"
                "    else begin\n"
                "      sync_0 <= btn_in; sync_1 <= sync_0;\n"
                "      if (sync_1 != btn_clean) begin\n"
                "        cnt <= cnt + 3'd1;\n"
                "        if (cnt == 3'b111) begin btn_clean <= sync_1; cnt <= 0; end\n"
                "      end else cnt <= 0;\n"
                "      btn_pressed_pulse <= (btn_clean == 1'b0 && sync_1 == 1'b1);\n"
                "    end\n"
                "  end\nendmodule\n"
            )
            tb_txt = render_testbench(plan_deb)
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                (wd / "tb.v").write_text(tb_txt, encoding="ascii")
                (wd / "good.v").write_text(good_rtl, encoding="ascii")
                st_ok, log_ok = flow.simulate(wd, "good.v", "tb.v", "tb_button_debouncer")
                self.assertEqual(st_ok, "passed", log_ok)
                (wd / "bad.v").write_text(buggy_attempt3, encoding="ascii")
                st_bad, _ = flow.simulate(wd, "bad.v", "tb.v", "tb_button_debouncer")
                self.assertEqual(st_bad, "failed")

    def test_contract_must_reset_in_its_first_case(self):
        # 1) validate_contract must reject sequential contract with reset port when Case 1 forgets to assert reset
        missing_rst_case1 = {
            "top": "reg_mod",
            "behavior": "Bộ thanh ghi có reset đồng bộ rst=1 đưa q=0",
            "inputs": {"clk": 1, "rst": 1, "d": 1},
            "outputs": {"q": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [
                {"in": {"rst": 0, "d": 1}, "out": {"q": 1}},
                {"in": {"rst": 0, "d": 0}, "out": {"q": 0}},
            ],
        }
        with self.assertRaises(ValueError):
            validate_contract(missing_rst_case1)

    def test_led_blinker_single_and_dual_speed_oracle(self):
        prompt_2sp = (
            "Tạo module den_nhap_nhay_2tocdo hoạt động tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa bộ đếm về 0 và led=0. "
            "Ngõ vào: clk (1 bit), rst (1 bit), en (1 bit), fast_mode (1 bit: 1 là nháy nhanh, 0 là nháy chậm); ngõ ra: led (1 bit). "
            "Khi rst=0 và en=1: dùng bộ đếm 3 bit tăng lên 1 ở mỗi cạnh lên clk; nếu fast_mode=1 thì khi bộ đếm đạt 1 sẽ đảo led "
            "và reset bộ đếm về 0 (đảo mỗi 2 chu kỳ); nếu fast_mode=0 thì khi bộ đếm đạt 3 sẽ đảo led và reset bộ đếm về 0 (đảo mỗi 4 chu kỳ). "
            "Khi en=0 thì giữ nguyên trạng thái led và bộ đếm."
        )
        plan_2sp = {
            "top": "den_nhap_nhay_2tocdo",
            "behavior": "Đèn nhấp nháy 2 tốc độ",
            "inputs": {"clk": 1, "rst": 1, "en": 1, "fast_mode": 1},
            "outputs": {"led": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1, "en": 0, "fast_mode": 0}, "out": {"led": 0}}] * 3,
        }
        self.assertTrue(reconcile_sequential_oracle(plan_2sp, prompt_2sp))
        validate_contract(plan_2sp)
        leds = [c["out"]["led"] for c in plan_2sp["cases"]]
        # Cycle 0 rst->0; slow mode 4 cycles->[0,0,0,1]; hold en=0 2 cycles->[1,1]; fast mode 4 cycles->[1,0,0,1]; rst->0
        self.assertEqual(leds, [0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 1, 0])

        prompt_1sp = (
            "Tạo module den_nhap_nhay hoạt động tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa bộ đếm về 0 và led=0. "
            "Ngõ vào: clk, rst, en; ngõ ra: led. Khi rst=0 và en=1: đếm từ 0 đến 3, đạt 3 đảo led và về 0."
        )
        plan_1sp = {
            "top": "den_nhap_nhay",
            "behavior": "Đèn nhấp nháy",
            "inputs": {"clk": 1, "rst": 1, "en": 1},
            "outputs": {"led": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [{"in": {"rst": 1, "en": 0}, "out": {"led": 0}}] * 3,
        }
        self.assertTrue(reconcile_sequential_oracle(plan_1sp, prompt_1sp))
        validate_contract(plan_1sp)
        self.assertEqual([c["out"]["led"] for c in plan_1sp["cases"]], [0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 0, 0])

        if find_iverilog():
            rtl_2sp = (
                "module den_nhap_nhay_2tocdo(input wire clk, input wire rst, input wire en, input wire fast_mode, output reg led);\n"
                "  reg [2:0] count;\n"
                "  always @(posedge clk) begin\n"
                "    if (rst) begin count <= 3'd0; led <= 1'b0; end\n"
                "    else if (en) begin\n"
                "      count <= count + 3'd1;\n"
                "      if (fast_mode) begin if (count == 3'd1) begin led <= ~led; count <= 3'd0; end end\n"
                "      else begin if (count == 3'd3) begin led <= ~led; count <= 3'd0; end end\n"
                "    end\n"
                "  end\nendmodule\n"
            )
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                (wd / "dut.v").write_text(rtl_2sp, encoding="ascii")
                (wd / "tb.v").write_text(render_testbench(plan_2sp), encoding="ascii")
                st, log = flow.simulate(wd, "dut.v", "tb.v", "tb_den_nhap_nhay_2tocdo")
                self.assertEqual(st, "passed", log)

    def test_updown_counter_underscore_and_priority_barrel_alu_seq_oracles(self):
        # 1. Up/Down counter with underscore top name and "tăng ... giảm" wording (0 - 1 wraps to 15)
        ud_plan = {
            "top": "dem_len_xuong_4bit",
            "behavior": "Đếm tăng hoặc giảm",
            "inputs": {"clk": 1, "rst": 1, "en": 1, "up": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [],
        }
        ud_prompt = (
            "Tạo module dem_len_xuong_4bit tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa q 4 bit về 0, "
            "en=0 giữ nguyên, en=1 đếm tăng khi up=1 và giảm khi up=0."
        )
        self.assertTrue(reconcile_sequential_oracle(ud_plan, ud_prompt))
        validate_contract(ud_plan)
        self.assertEqual(ud_plan["cases"][-1]["out"]["q"], 15)

        # 2. Synchronous Priority Encoder 8-to-3 (even if planner omitted synchronous_reset field)
        pe_spec = (ROOT / "benchmarks/verilog_eval/priority_encoder_8to3.md").read_text(encoding="utf-8")
        pe_plan = {
            "top": "priority_encoder_8to3",
            "behavior": "Bộ mã hóa ưu tiên 8 sang 3",
            "inputs": {"clk": 1, "rst": 1, "d_in": 8},
            "outputs": {"binary_out": 3, "valid": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": None,
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(pe_plan, pe_spec))
        validate_contract(pe_plan)
        self.assertTrue(any(cs["out"]["binary_out"] == 7 and cs["out"]["valid"] == 1 for cs in pe_plan["cases"]))

        # 3. Synchronous Barrel Shifter 4-bit
        bs_spec = (ROOT / "benchmarks/veriprefer/barrel_shifter_4bit.md").read_text(encoding="utf-8")
        bs_plan = {
            "top": "barrel_shifter_4bit",
            "behavior": "Bộ dịch vòng 4-bit",
            "inputs": {"clk": 1, "rst": 1, "data_in": 4, "shift_amt": 2, "dir": 1},
            "outputs": {"data_out": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": "rst",
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(bs_plan, bs_spec))
        validate_contract(bs_plan)

        # 4. Synchronous ALU 4-bit (zero=1 when reset alu_out=0)
        alu_spec = (ROOT / "benchmarks/rtllm/alu_4bit.md").read_text(encoding="utf-8")
        alu_plan = {
            "top": "alu_4bit",
            "behavior": "ALU 4-bit",
            "inputs": {"clk": 1, "rst": 1, "a": 4, "b": 4, "opcode": 3},
            "outputs": {"alu_out": 4, "zero": 1, "carry": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": "rst",
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(alu_plan, alu_spec))
        validate_contract(alu_plan)
        self.assertEqual(alu_plan["cases"][0]["out"], {"alu_out": 0, "zero": 1, "carry": 0})

        # 5. Non-overlapping Sequence Detector 1011 with state_out[2:0]
        seq_spec = (ROOT / "benchmarks/veriprefer/sequence_detector_1011.md").read_text(encoding="utf-8")
        seq_plan = {
            "top": "sequence_detector_1011",
            "behavior": "FSM phát hiện chuỗi 1011",
            "inputs": {"clk": 1, "rst": 1, "din": 1},
            "outputs": {"detected": 1, "state_out": 3},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "synchronous_reset": "rst",
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(seq_plan, seq_spec))
        validate_contract(seq_plan)
        self.assertGreaterEqual(sum(cs["out"]["detected"] for cs in seq_plan["cases"]), 2)

        if find_iverilog():
            rtl_cases = [
                (
                    ud_plan,
                    "module dem_len_xuong_4bit(input clk, rst, en, up, output reg [3:0] q);\n"
                    "always @(posedge clk) if (rst) q<=0; else if (en) q <= up ? q+4'd1 : q-4'd1;\nendmodule\n",
                ),
                (
                    pe_plan,
                    "module priority_encoder_8to3(input clk, rst, input [7:0] d_in, output reg [2:0] binary_out, output reg valid);\n"
                    "always @(posedge clk) if (rst) begin binary_out<=0; valid<=0; end else begin\n"
                    "  valid <= |d_in;\n"
                    "  casez (d_in) 8'b1???????: binary_out<=7; 8'b01??????: binary_out<=6; 8'b001?????: binary_out<=5;\n"
                    "    8'b0001????: binary_out<=4; 8'b00001???: binary_out<=3; 8'b000001??: binary_out<=2;\n"
                    "    8'b0000001?: binary_out<=1; default: binary_out<=0; endcase\nend\nendmodule\n",
                ),
                (
                    bs_plan,
                    "module barrel_shifter_4bit(input clk, rst, input [3:0] data_in, input [1:0] shift_amt, input dir, output reg [3:0] data_out);\n"
                    "always @(posedge clk) if (rst) data_out<=0; else if (dir) begin\n"
                    "  case (shift_amt) 2'd0: data_out<=data_in; 2'd1: data_out<={data_in[0],data_in[3:1]};\n"
                    "    2'd2: data_out<={data_in[1:0],data_in[3:2]}; default: data_out<={data_in[2:0],data_in[3]}; endcase\n"
                    "end else begin\n"
                    "  case (shift_amt) 2'd0: data_out<=data_in; 2'd1: data_out<={data_in[2:0],data_in[3]};\n"
                    "    2'd2: data_out<={data_in[1:0],data_in[3:2]}; default: data_out<={data_in[0],data_in[3:1]}; endcase\n"
                    "end\nendmodule\n",
                ),
                (
                    alu_plan,
                    "module alu_4bit(input clk, rst, input [3:0] a, b, input [2:0] opcode, output reg [3:0] alu_out, output wire zero, output reg carry);\n"
                    "assign zero = (alu_out == 4'd0);\n"
                    "always @(posedge clk) if (rst) begin alu_out<=0; carry<=0; end else begin carry<=0;\n"
                    "  case (opcode) 3'b000: {carry,alu_out}<={1'b0,a}+{1'b0,b}; 3'b001: {carry,alu_out}<={1'b0,a}-{1'b0,b};\n"
                    "    3'b010: alu_out<=a&b; 3'b011: alu_out<=a|b; 3'b100: alu_out<=a^b;\n"
                    "    3'b101: alu_out<=~a; 3'b110: alu_out<=a<<1; default: alu_out<=(a==b); endcase\nend\nendmodule\n",
                ),
                (
                    seq_plan,
                    "module sequence_detector_1011(input clk, rst, din, output wire detected, output wire [2:0] state_out);\n"
                    "localparam [2:0] S0=3'd0, S1=3'd1, S2=3'd2, S3=3'd3, S4=3'd4;\n"
                    "reg [2:0] state;\nassign state_out = state; assign detected = (state == S4);\n"
                    "always @(posedge clk) if (rst) state<=S0; else case (state)\n"
                    "  S0: state <= din ? S1 : S0; S1: state <= din ? S1 : S2; S2: state <= din ? S3 : S0;\n"
                    "  S3: state <= din ? S4 : S2; S4: state <= S0; default: state <= S0;\nendcase\nendmodule\n",
                ),
            ]
            with tempfile.TemporaryDirectory() as d:
                for p_obj, rtl_src in rtl_cases:
                    wd = Path(d) / p_obj["top"]
                    wd.mkdir()
                    (wd / "dut.v").write_text(rtl_src, encoding="ascii")
                    (wd / "tb.v").write_text(render_testbench(p_obj), encoding="ascii")
                    st, log = flow.simulate(wd, "dut.v", "tb.v", "tb_" + p_obj["top"])
                    self.assertEqual(st, "passed", f"{p_obj['top']}: {log}")

    def test_interface_first_fastpath_and_unnamed_block_diagnostic(self):
        fifo_spec = (ROOT / "benchmarks/rtllm/fifo_syn.md").read_text(encoding="utf-8")
        fenced_iface = (
            "```json\n"
            + json.dumps({
                "top": "fifo_syn",
                "behavior": "FIFO 8x8 đồng bộ",
                "inputs": {"clk": 1, "rst": 1, "wr_en": 1, "rd_en": 1, "data_in": 8},
                "outputs": {"data_out": 8, "full": 1, "empty": 1},
                "clock": {"name": "clk", "edge": "posedge", "mhz": None},
                "synchronous_reset": "rst",
                "asynchronous_reset": None,
                "oracle": None,
                "cases": [],
            })
            + "\n```"
        )
        seen_ins = []

        def fake_gen(q, ins, obj, temperature=0.0):
            seen_ins.append(ins)
            return fenced_iface, {}

        with tempfile.TemporaryDirectory() as d:
            report = {"planning_usage": []}
            plan, _ = design.plan_design(fifo_spec, fake_gen, Path(d), report)
            self.assertEqual(len(seen_ins), 1)
            self.assertEqual(seen_ins[0], design.INTERFACE_ONLY_PLAN)
            self.assertTrue(report.get("oracle_reconciled"))
            self.assertTrue(report.get("plan_fastpath"))
            self.assertEqual(len(plan["cases"]), 6)

        # No oracle for this interface: ask for an executable reference, never for hand-worked rows
        weird_alu_prompt = (
            "Thiết kế khối alu custom đồng bộ clk, rst=1 reset với opcode 3-bit (3'b000 cộng, thêm chế độ đặc biệt) "
            "cổng ctrl lạ nên oracle bỏ qua."
        )
        empty_iface = json.dumps({
            "top": "custom_alu",
            "behavior": "ALU tùy biến",
            "inputs": {"clk": 1, "rst": 1, "ctrl": 2, "x": 4},
            "outputs": {"y": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [],
        })
        full_plan = json.dumps({
            "top": "custom_alu",
            "behavior": "ALU tùy biến",
            "inputs": {"clk": 1, "rst": 1, "ctrl": 2, "x": 4},
            "outputs": {"y": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [
                {"in": {"rst": 1, "ctrl": 0, "x": 0}, "out": {"y": 0}},
                {"in": {"rst": 0, "ctrl": 1, "x": 5}, "out": {"y": 5}},
            ],
        })
        calls_deg = []

        def fake_degrade(q, ins, obj, temperature=0.0):
            calls_deg.append(ins)
            return (empty_iface if len(calls_deg) == 1 else full_plan), {}

        with tempfile.TemporaryDirectory() as d:
            plan2, _ = design.plan_design(weird_alu_prompt, fake_degrade, Path(d), {"planning_usage": []})
            self.assertEqual(calls_deg, [design.INTERFACE_ONLY_PLAN] + [design.PYTHON_REF_FOR_HEADER_PLAN] * 2)
            self.assertEqual((plan2["verification_mode"], plan2["cases"]), ("smoke_vectors", []))

        diag = flow.reflection_diagnostic(
            "",
            "attempt-3/m.v:34: error: Variable declaration in unnamed block requires SystemVerilog.",
        )
        self.assertIn("Verilog-2001 syntax error", diag)

        buggy_alu = (
            "module alu_4bit(input clk, rst, input [3:0] a, b, input [2:0] opcode, "
            "output reg [3:0] alu_out, output reg zero, output reg carry);\n"
            "always @(posedge clk) begin\n"
            "  if (rst) begin alu_out <= 4'd0; zero <= 1'b1; carry <= 1'b0; end\n"
            "  else begin\n"
            "    {carry, alu_out} <= {1'b0, a} + {1'b0, b};\n"
            "    zero <= (alu_out == 4'd0);\n"
            "  end\nend\nendmodule\n"
        )
        alu_contract = {
            "top": "alu_4bit",
            "inputs": {"clk": 1, "rst": 1, "a": 4, "b": 4, "opcode": 3},
            "outputs": {"alu_out": 4, "zero": 1, "carry": 1},
            "cases": [
                {"in": {"rst": 1, "a": 0, "b": 0, "opcode": 0}, "out": {"alu_out": 0, "zero": 1, "carry": 0}},
                {"in": {"rst": 0, "a": 3, "b": 4, "opcode": 0}, "out": {"alu_out": 7, "zero": 0, "carry": 0}},
            ],
        }
        diag_lag = flow.reflection_diagnostic(
            buggy_alu,
            "SPEC2RTL_FAIL case=2 after zero expected=0 actual=1",
            contract=alu_contract,
        )
        self.assertIn("NBA 1-CYCLE LAG BUG", diag_lag)

    def _sim_oracle(self, plan: dict, prompt: str, rtl: str) -> None:
        self.assertTrue(reconcile_sequential_oracle(plan, prompt))
        validate_contract(plan)
        if find_iverilog() or find_modelsim():
            with tempfile.TemporaryDirectory() as d:
                wd = Path(d)
                (wd / "tb.v").write_text(render_testbench(plan), encoding="ascii")
                (wd / "dut.v").write_text(rtl, encoding="utf-8")
                status, log = flow.simulate(wd, "dut.v", "tb.v", f"tb_{plan['top']}")
                self.assertEqual(status, "passed", log)

    def test_expanded_hardware_limits_128_ports_512_bit_and_256_fifo(self):
        big_in = {f"x{i}": 1 for i in range(100)}
        plan_ok = {
            "top": "wide_ok",
            "behavior": "100 cổng và bus 512-bit",
            "inputs": big_in,
            "outputs": {"y": 512},
            "clock": None,
            "cases": [
                {"in": {f"x{i}": 0 for i in range(100)}, "out": {"y": 0}},
                {"in": {f"x{i}": 1 for i in range(100)}, "out": {"y": 0}},
            ],
        }
        validate_contract(plan_ok)
        # 129 input ports must fail
        plan_too_many = dict(plan_ok, inputs={f"x{i}": 1 for i in range(129)})
        with self.assertRaises(ValueError):
            validate_contract(plan_too_many)
        # 513-bit bus must fail
        plan_too_wide = dict(plan_ok, outputs={"y": 513})
        with self.assertRaises(ValueError):
            validate_contract(plan_too_wide)
        # 128-deep FIFO accepted cleanly
        fifo_128 = {
            "top": "fifo128",
            "behavior": "FIFO đồng bộ độ sâu 128 phần tử 8-bit",
            "inputs": {"clk": 1, "rst": 1, "wr_en": 1, "rd_en": 1, "data_in": 8},
            "outputs": {"data_out": 8, "full": 1, "empty": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst",
            "cases": [],
        }
        self.assertTrue(reconcile_sequential_oracle(fifo_128, fifo_128["behavior"]))
        validate_contract(fifo_128)

    def test_linter_hoists_unnamed_block_reg_declarations_for_iverilog_v2001(self):
        from verilog_linter import VerilogLinter

        sv_mul = """module mul4_bad(
    input wire clk, input wire rst, input wire start,
    input wire [3:0] a, input wire [3:0] b,
    output reg [7:0] product, output reg done
);
    reg busy;
    reg [1:0] cnt;
    reg [7:0] acc;
    reg [3:0] m_reg;
    always @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0; cnt <= 2'd0; acc <= 8'd0; m_reg <= 4'd0; product <= 8'd0; done <= 1'b0;
        end else if (!busy) begin
            done <= 1'b0;
            if (start) begin m_reg <= a; acc <= {4'd0, b}; cnt <= 2'd0; busy <= 1'b1; end
        end else begin
            reg [4:0] sum;
            reg [7:0] next_acc;
            sum = acc[0] ? ({1'b0, acc[7:4]} + {1'b0, m_reg}) : {1'b0, acc[7:4]};
            next_acc = {sum, acc[3:1]};
            acc <= next_acc;
            if (cnt == 2'd3) begin busy <= 1'b0; product <= next_acc; done <= 1'b1; end
            else cnt <= cnt + 2'd1;
        end
    end
endmodule
"""
        fixed = VerilogLinter.sanitize_verilog_code(sv_mul, normalize_sv=True)
        self.assertLess(fixed.index("reg [4:0] sum;"), fixed.index("always @(posedge clk)"))
        self.assertLess(fixed.index("reg [7:0] next_acc;"), fixed.index("always @(posedge clk)"))
        iv_info = find_iverilog()
        iv_bin = iv_info["iverilog"] if isinstance(iv_info, dict) else iv_info
        if iv_bin:
            import subprocess
            with tempfile.TemporaryDirectory() as d:
                vp = Path(d) / "mul4_bad.v"
                vp.write_text(fixed, encoding="utf-8")
                res = subprocess.run([iv_bin, "-g2005", "-o", str(Path(d) / "a.vvp"), str(vp)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_oracle_pulse_detector_rising_falling_both_simulate(self):
        configs = [
            ("pulse_rise", "Mạch phát hiện cạnh lên (pulse_detector)", "din & (~prev_d)"),
            ("pulse_fall", "Mạch phát hiện cạnh xuống (falling edge)", "(~din) & prev_d"),
            ("pulse_both", "Mạch phát hiện cả hai cạnh (both edge)", "din ^ prev_d"),
        ]
        for top, prompt, expr in configs:
            plan = {
                "top": top, "behavior": prompt,
                "inputs": {"clk": 1, "rst": 1, "din": 1},
                "outputs": {"pulse_out": 1},
                "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
                "synchronous_reset": "rst", "cases": [],
            }
            rtl = f"""module {top}(input wire clk, input wire rst, input wire din, output reg pulse_out);
    reg prev_d;
    always @(posedge clk) begin
        if (rst) begin prev_d <= 1'b0; pulse_out <= 1'b0; end
        else begin prev_d <= din; pulse_out <= {expr}; end
    end
endmodule
"""
            self._sim_oracle(plan, prompt, rtl)

    def test_oracle_async_rstn_counter_behavior_and_simulate(self):
        plan = {
            "top": "dem_async_rstn",
            "behavior": "Bộ đếm 4-bit reset bất đồng bộ tích cực mức thấp rst_n",
            "inputs": {"clk": 1, "rst_n": 1, "en": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": None,
            "asynchronous_reset": {"name": "rst_n", "edge": "negedge"},
            "cases": [],
        }
        rtl = """module dem_async_rstn(input wire clk, input wire rst_n, input wire en, output reg [3:0] q);
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) q <= 4'd0;
        else if (en) q <= q + 4'd1;
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)
        self.assertIn("negedge rst_n", plan["behavior"])

    def test_oracle_universal_shift_reg_simulate(self):
        plan = {
            "top": "shift_reg_universal",
            "behavior": "Thanh ghi dịch đa năng 4-bit",
            "inputs": {"clk": 1, "rst": 1, "mode": 2, "sin_r": 1, "sin_l": 1, "data_in": 4},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module shift_reg_universal(input wire clk, input wire rst, input wire [1:0] mode,
    input wire sin_r, input wire sin_l, input wire [3:0] data_in, output reg [3:0] q);
    always @(posedge clk) begin
        if (rst) q <= 4'd0;
        else case (mode)
            2'b00: q <= q;
            2'b01: q <= {sin_r, q[3:1]};
            2'b10: q <= {q[2:0], sin_l};
            2'b11: q <= data_in;
            default: q <= q;
        endcase
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_sipo_shift_reg_simulate(self):
        plan = {
            "top": "sipo_4bit",
            "behavior": "Thanh ghi dịch SIPO 4-bit nối tiếp sang song song",
            "inputs": {"clk": 1, "rst": 1, "en": 1, "sin": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module sipo_4bit(input wire clk, input wire rst, input wire en, input wire sin, output reg [3:0] q);
    always @(posedge clk) begin
        if (rst) q <= 4'd0;
        else if (en) q <= {q[2:0], sin};
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_gray_counter_simulate(self):
        plan = {
            "top": "gray_counter_4bit",
            "behavior": "Bộ đếm Gray 4-bit đồng bộ",
            "inputs": {"clk": 1, "rst": 1, "en": 1},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module gray_counter_4bit(input wire clk, input wire rst, input wire en, output reg [3:0] q);
    reg [3:0] cnt, next_cnt;
    always @(posedge clk) begin
        if (rst) begin cnt <= 4'd0; q <= 4'd0; end
        else if (en) begin next_cnt = cnt + 4'd1; cnt <= next_cnt; q <= next_cnt ^ (next_cnt >> 1); end
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_ring_and_johnson_counters_simulate(self):
        ring_plan = {
            "top": "ring4", "behavior": "Bộ đếm vòng ring counter 4-bit",
            "inputs": {"clk": 1, "rst": 1}, "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        ring_rtl = """module ring4(input wire clk, input wire rst, output reg [3:0] q);
    always @(posedge clk) begin
        if (rst) q <= 4'd1;
        else q <= {q[2:0], q[3]};
    end
endmodule
"""
        self._sim_oracle(ring_plan, ring_plan["behavior"], ring_rtl)

        john_plan = {
            "top": "johnson4", "behavior": "Bộ đếm Johnson 4-bit",
            "inputs": {"clk": 1, "rst": 1}, "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        john_rtl = """module johnson4(input wire clk, input wire rst, output reg [3:0] q);
    always @(posedge clk) begin
        if (rst) q <= 4'd0;
        else q <= {q[2:0], ~q[3]};
    end
endmodule
"""
        self._sim_oracle(john_plan, john_plan["behavior"], john_rtl)

    def test_oracle_shift_add_multiplier_4bit_simulate(self):
        plan = {
            "top": "nhan_cong_dich_phai_4bit",
            "behavior": "Mạch nhân cộng dịch phải 4-bit start/done",
            "inputs": {"clk": 1, "rst": 1, "start": 1, "a": 4, "b": 4},
            "outputs": {"product": 8, "done": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module nhan_cong_dich_phai_4bit(input wire clk, input wire rst, input wire start,
    input wire [3:0] a, input wire [3:0] b, output reg [7:0] product, output reg done);
    reg busy; reg [1:0] cnt; reg [7:0] acc; reg [3:0] m_reg; reg [4:0] sum; reg [7:0] next_acc;
    always @(posedge clk) begin
        if (rst) begin busy <= 0; cnt <= 0; acc <= 0; m_reg <= 0; product <= 0; done <= 0; end
        else if (!busy) begin
            done <= 0;
            if (start) begin m_reg <= a; acc <= {4'd0, b}; cnt <= 0; busy <= 1; end
        end else begin
            sum = acc[0] ? ({1'b0, acc[7:4]} + {1'b0, m_reg}) : {1'b0, acc[7:4]};
            next_acc = {sum, acc[3:1]};
            acc <= next_acc;
            if (cnt == 2'd3) begin busy <= 0; product <= next_acc; done <= 1; end
            else cnt <= cnt + 2'd1;
        end
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_uart_rx_8n1_simulate(self):
        plan = {
            "top": "uart_rx_8n1",
            "behavior": "Bộ thu UART RX 8N1 1 clock/bit",
            "inputs": {"clk": 1, "rst": 1, "rx": 1},
            "outputs": {"data_out": 8, "valid": 1},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module uart_rx_8n1(input wire clk, input wire rst, input wire rx, output reg [7:0] data_out, output reg valid);
    localparam [1:0] IDLE = 2'd0, DATA = 2'd1, STOP = 2'd2;
    reg [1:0] state; reg [2:0] bit_idx; reg [7:0] shift_reg;
    always @(posedge clk) begin
        if (rst) begin state <= IDLE; bit_idx <= 0; shift_reg <= 0; data_out <= 0; valid <= 0; end
        else begin
            valid <= 0;
            case (state)
                IDLE: if (!rx) begin bit_idx <= 0; state <= DATA; end
                DATA: begin
                    shift_reg[bit_idx] <= rx;
                    if (bit_idx == 3'd7) state <= STOP;
                    else bit_idx <= bit_idx + 3'd1;
                end
                STOP: begin if (rx) begin data_out <= shift_reg; valid <= 1; end state <= IDLE; end
                default: state <= IDLE;
            endcase
        end
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_single_port_ram_16x8_simulate(self):
        plan = {
            "top": "single_port_ram",
            "behavior": "RAM đơn cổng đồng bộ 16x8-bit",
            "inputs": {"clk": 1, "rst": 1, "we": 1, "addr": 4, "din": 8},
            "outputs": {"dout": 8},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module single_port_ram(input wire clk, input wire rst, input wire we,
    input wire [3:0] addr, input wire [7:0] din, output reg [7:0] dout);
    reg [7:0] mem [0:15];
    always @(posedge clk) begin
        if (rst) dout <= 8'd0;
        else if (we) begin mem[addr] <= din; dout <= din; end
        else dout <= mem[addr];
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)

    def test_oracle_lfsr_8bit_simulate(self):
        plan = {
            "top": "lfsr_8bit",
            "behavior": "Thanh ghi dịch phản hồi tuyến tính LFSR 8-bit",
            "inputs": {"clk": 1, "rst": 1, "en": 1},
            "outputs": {"q": 8},
            "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
            "synchronous_reset": "rst", "cases": [],
        }
        rtl = """module lfsr_8bit(input wire clk, input wire rst, input wire en, output reg [7:0] q);
    always @(posedge clk) begin
        if (rst) q <= 8'd1;
        else if (en) q <= {q[6:0], q[7] ^ q[5] ^ q[4] ^ q[3]};
    end
endmodule
"""
        self._sim_oracle(plan, plan["behavior"], rtl)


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
