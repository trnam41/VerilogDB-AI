"""Regression tests for the natural-language entry point and the vector oracle."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import design
from design_contract import record_sync_reset, render_testbench, validate_contract


def and_plan():
    return {"top": "and2", "behavior": "y = a AND b", "inputs": {"a": 1, "b": 1},
            "outputs": {"y": 1}, "clock": None, "oracle": {"y": "a & b"},
            "cases": [{"in": {"a": a, "b": b}, "out": {"y": a & b}}
                      for a in range(2) for b in range(2)]}


class DesignTests(unittest.TestCase):
    def test_clock_edge_synonyms_do_not_trigger_question(self):
        for edge, expected in (("rising", "posedge"), ("falling edge", "negedge")):
            reply = {"top": "counter", "inputs": {"clk": 1}, "outputs": {"q": 8},
                     "clock": {"name": "clk", "edge": edge}, "cases": [], "behavior": "count"}
            with tempfile.TemporaryDirectory() as d:
                plan, _ = design.plan_design("counter", lambda *args: (json.dumps(reply), {}),
                                             Path(d), {"planning_usage": []}, external_bench=True)
                self.assertEqual(plan["clock"]["edge"], expected)

    def test_null_port_width_is_retried_not_a_crash(self):
        prompt = ("Thiết kế RAM đơn cổng đồng bộ 16 x 8-bit (single_port_ram) tại cạnh lên clk, reset đồng bộ rst=1 "
                  "đưa dout về 0; we=1 ghi và xuất dout<=din, we=0 đọc dout<=mem[addr].")

        def reply(addr_width):
            return json.dumps({
                "top": "single_port_ram", "behavior": "ram", "outputs": {"dout": 8}, "synchronous_reset": "rst",
                "inputs": {"clk": 1, "rst": 1, "we": 1, "addr": addr_width, "din": 8},
                "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "cases": []}), {}

        with tempfile.TemporaryDirectory() as d, patch.object(design, "api_generate", side_effect=[reply(None), reply(4)]) as g:
            plan, _ = design.plan_design(prompt, g, Path(d), {"planning_usage": []})
        self.assertEqual(plan["inputs"]["addr"], 4)
        self.assertIn("addr", g.call_args.args[0].split("Validator error:")[1])

    def test_fifo_keeps_write_enable_held_constant_in_planned_rows(self):
        prompt = ("Thiết kế bộ nhớ đệm FIFO đồng bộ fifo_syn độ sâu 8 (8 phần tử 8-bit) tại cạnh lên clk, "
                  "reset đồng bộ rst=1 làm rỗng FIFO.")
        plan = {"top": "fifo_syn", "behavior": "fifo", "synchronous_reset": "rst",
                "inputs": {"clk": 1, "rst": 1, "wr_en": 1, "rd_en": 1, "din": 8},
                "outputs": {"dout": 8, "full": 1, "empty": 1}, "clock": {"name": "clk", "edge": "posedge", "mhz": None},
                "cases": [{"in": {"rst": int(i == 0), "wr_en": 1, "rd_en": int(i > 2), "din": i},
                           "out": {"dout": 0, "full": 0, "empty": int(i == 0)}} for i in range(5)]}
        with tempfile.TemporaryDirectory() as d:
            fixed, _ = design.plan_design(prompt, lambda *a, **k: (json.dumps(plan), {}), Path(d), {"planning_usage": []})
        self.assertIn("wr_en", fixed["inputs"])
        self.assertTrue(fixed["oracle_reconciled"])

    def test_fifo_header_without_controls_is_retried_not_smoke_passed(self):
        prompt = ("Thiết kế bộ nhớ đệm FIFO đồng bộ fifo_syn độ sâu 8 (8 phần tử 8-bit) tại cạnh lên clk, "
                  "reset đồng bộ rst=1 làm rỗng FIFO.")
        bare = {"top": "fifo_syn", "behavior": "fifo", "synchronous_reset": "rst",
                "inputs": {"clk": 1, "rst": 1, "din": 8}, "outputs": {"dout": 8},
                "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "cases": []}
        full = {**bare, "inputs": {**bare["inputs"], "wr_en": 1, "rd_en": 1},
                "outputs": {"dout": 8, "full": 1, "empty": 1}}
        with tempfile.TemporaryDirectory() as d, patch.object(
            design, "api_generate", side_effect=[(json.dumps(p), {}) for p in (bare, full)]
        ) as g:
            plan, _ = design.plan_design(prompt, g, Path(d), {"planning_usage": []})
        self.assertIn("wr_en, rd_en", g.call_args.args[0])
        self.assertTrue(plan["oracle_reconciled"])
        self.assertNotEqual(plan.get("verification_mode"), "smoke_vectors")

    def test_plan_contradicting_the_request_is_retried_then_reported(self):
        comb = {"top": "nhan", "behavior": "p = a * b", "inputs": {"a": 4, "b": 4}, "outputs": {"product": 8},
                "clock": None, "oracle": {"product": "a * b"}, "cases": [{"in": {"a": 3, "b": 5}, "out": {"product": 15}}]}
        seq = {**comb, "inputs": {"clk": 1, "rst": 1, "start": 1, "a": 4, "b": 4}, "outputs": {"product": 8, "done": 1},
               "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "synchronous_reset": "rst", "oracle": None, "cases": []}
        ask = "Thiết kế mạch nhân cộng dịch phải không dấu 4-bit"
        for replies, clocked in (([comb, seq], True), ([comb] * 3, False)):
            report = {"planning_usage": []}
            model = unittest.mock.Mock(side_effect=[(json.dumps(r), {}) for r in replies])
            with tempfile.TemporaryDirectory() as d:
                plan, _ = design.plan_design(ask, model, Path(d), report)
            self.assertEqual((bool(plan["clock"]), "plan_conflict" in report), (clocked, not clocked))
            self.assertTrue(plan["oracle_reconciled"])
        self.assertIn("start, a, b", model.call_args.args[0])

        def conflict(prompt, clock):
            return bool(design._request_conflict({"top": "x", "inputs": {}, "clock": clock and {"name": "clk"}}, prompt))

        for prompt, without_clock, with_clock in (
            ("FSM phát hiện chuỗi 1011", True, False),
            ("Bộ cộng 8 bit, mạch tổ hợp", False, True),
            ("So sánh hai số 4 bit, không có clk", False, True),
            ("Bộ đệm 3 trạng thái 8 bit", False, False),
            ("ALU 8 bit cộng, dịch trái, dịch phải", False, False),
            ("A gate without any registers or clock signals", False, False),
            ("FSM có ngõ ra là mạch tổ hợp", False, False),
        ):
            self.assertEqual((conflict(prompt, None), conflict(prompt, True)), (without_clock, with_clock), prompt)

    def test_hand_written_rows_are_replaced_by_an_executed_reference(self):
        prompt = "Thiết kế mạch PWM 4-bit (pwm_4bit) tại cạnh lên clk, rst=1 đưa bộ đếm và pwm_out về 0; pwm_out=1 khi cnt < duty."
        plan = {"top": "pwm_4bit", "behavior": "PWM 4 bit", "inputs": {"clk": 1, "rst": 1, "duty": 4}, "outputs": {"pwm_out": 1},
                "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "synchronous_reset": "rst",
                "cases": [{"in": {"rst": 1, "duty": 0}, "out": {"pwm_out": 0}}, {"in": {"rst": 0, "duty": 8}, "out": {"pwm_out": 0}}]}
        good = {"ref_mode": "sequential", "stimuli": [{"rst": 1, "duty": 0}] + [{"rst": 0, "duty": 2}] * 4,
                "python_ref": "def step(state, inp):\n    c = state.get('c', 0)\n    if inp['rst']:\n        state['c'] = 0\n"
                              "        return {'pwm_out': 0}\n    state['c'] = (c + 1) & 15\n    return {'pwm_out': int(c < inp['duty'])}\n"}
        bad = {**good, "python_ref": "def step(state, inp):\n    return {'pwm_out': missing}\n"}
        for replies, mode in (([plan, bad, good], None), ([plan, bad, bad], "smoke_vectors")):
            model = unittest.mock.Mock(side_effect=[(json.dumps(r), {}) for r in replies])
            with tempfile.TemporaryDirectory() as d:
                got, _ = design.plan_design(prompt, model, Path(d), {"planning_usage": []})
            self.assertEqual(got.get("verification_mode"), mode)
            self.assertIn("rejected", model.call_args.args[0])
            if mode is None:
                self.assertEqual([c["out"]["pwm_out"] for c in got["cases"][:5]], [0, 1, 1, 0, 0])

    def test_short_bit_counter_prompt_asks_about_behavior(self):
        question = '{"questions":["Tên của port nhận bit 1"]}'
        with tempfile.TemporaryDirectory() as d, patch.object(design.sys.stdin, "isatty", return_value=False):
            report = {"planning_usage": []}
            plan, _ = design.plan_design("mạch đếm số bit 1 được nhập vào",
                                         lambda *args: (question, {}), Path(d), report)
            self.assertIsNone(plan)
            self.assertIn("theo clock", json.loads((Path(d) / "questions.json").read_bytes())[0])

    def test_fourth_reply_is_processed(self):
        replies = [('{"questions":["Tên của port nhận bit 1?"]}', {})] * 3
        replies += [('{"questions":["Nối tiếp hay song song?"]}', {}), (json.dumps(and_plan()), {})]
        with tempfile.TemporaryDirectory() as d, patch.object(design.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="Nối tiếp, din 1 bit.") as ask:
            model = unittest.mock.Mock(side_effect=replies)
            contract, prompt = design.plan_design("Đếm bit 1", model, Path(d), {"planning_usage": []})
            self.assertEqual((contract["top"], contract["oracle_reconciled"]), ("and2", True))
            ask.assert_called_once()
            self.assertIn("din 1 bit", model.call_args.args[0])
            self.assertIn("din 1 bit", prompt)

    def test_between_edge_reset_probe_detects_async_implementation(self):
        from model_flow import simulate
        from eda_finder import find_iverilog, find_modelsim
        if not (find_iverilog() or find_modelsim()):
            self.skipTest("requires HDL simulator")
        p = {"top": "ff", "inputs": {"clk": 1, "rst": 1, "d": 1}, "outputs": {"q": 1},
             "behavior": "D flip-flop, reset đồng bộ", "clock": {"name": "clk", "edge": "posedge"},
             "cases": [{"in": {"rst": 1, "d": 1}, "out": {"q": 0}},
                       {"in": {"rst": 0, "d": 1}, "out": {"q": 1}}]}
        record_sync_reset(p, p["behavior"])
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            tb = folder / "tb.v"
            rtl = folder / "ff.v"
            tb.write_text(render_testbench(p), encoding="ascii")
            for sensitivity, status in [("posedge clk or posedge rst", "failed"), ("posedge clk", "passed")]:
                rtl.write_text(f"module ff(input clk, rst, d, output reg q); always @({sensitivity}) "
                               "if (rst) q <= 0; else q <= d; endmodule", encoding="ascii")
                actual, log = simulate(folder, rtl, tb, "tb_ff")
                self.assertEqual(actual, status, log)

    def test_vectors_validate_values_and_direction(self):
        p = and_plan()
        p["cases"][0]["out"]["y"] = 2
        with self.assertRaises(ValueError):
            render_testbench(p)
        p = and_plan()
        p["cases"][0]["in"]["y"] = 0
        with self.assertRaises(ValueError):
            validate_contract(p)

    def test_questions_stop_noninteractive_generation(self):
        with tempfile.TemporaryDirectory() as d, patch.object(design.sys.stdin, "isatty", return_value=False):
            with patch.object(design, "api_generate", return_value=('{"questions":["Reset đồng bộ?"]}', {})) as g:
                rc = design.main(["--mode", "api", "--prompt", "Mạch đếm", "--out", d])
            run, = Path(d).iterdir()
            self.assertEqual(rc, 2)
            self.assertEqual(g.call_count, 1)
            self.assertFalse((run / "quartus").exists())
            self.assertEqual(json.loads((run / "summary.json").read_bytes())["status"], "needs_clarification")

    def test_reviewed_contract_can_build_bench_offline(self):
        p = and_plan()
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "reviewed.json"
            source.write_text(json.dumps(p), encoding="utf-8")
            out = Path(d) / "runs"
            with patch.object(design, "api_generate", side_effect=AssertionError):
                rc = design.main(["--mode", "api", "--plan-only", "--contract", str(source), "--out", str(out)])
            self.assertEqual(rc, 0)
            run, = out.iterdir()
            self.assertEqual((run / "testbench.v").read_text().count("if (sig_y !=="), 4)

    def test_api_design_keeps_oracle_fixed_through_repair(self):
        from eda_finder import find_iverilog, find_modelsim
        if not (find_iverilog() or find_modelsim()):
            self.skipTest("requires HDL simulator")
        src = "module and2(input a, input b, output y); assign y = a & b; endmodule"
        replies = [(json.dumps(and_plan()), {}), (src.replace("&", "|"), {}),
                   ("no usable second reference", {}), (src, {})]
        with tempfile.TemporaryDirectory() as d, patch.object(design, "api_generate", side_effect=replies) as g:
            self.assertEqual(design.main(["--mode", "api", "--prompt", "Cổng AND hai ngõ vào.",
                                         "--out", d, "--project-only"]), 0)
            run, = Path(d).iterdir()
            report = json.loads((run / "summary.json").read_bytes())
            self.assertEqual([a["status"] for a in report["attempts"]], ["failed", "passed"])
            self.assertIn("SPEC2RTL_FAIL", g.call_args.args[0])
            self.assertEqual(report["testbench"], "contract_vectors")
            self.assertTrue((run / "quartus/and2.qpf").is_file())
