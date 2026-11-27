"""Unit tests for the upgraded VerilogDB pipeline:
- Bilingual Semantic + Structural RAG retrieval
- Prompt hygiene (anonymized RAG module names)
- Static VerilogLinter (parameterized headers, latch detection, SV->V2001 normalization, sync/async reset checks)
- Asynchronous reset contract validation
- Data Flywheel harvesting & VeriPrefer repair-pair extraction
"""
import json
from pathlib import Path
import tempfile
import unittest

from bdf_generator import BDFGenerator
from design_contract import reconcile_combinational_oracle, record_sync_reset, validate_contract
import flywheel
from knowledge_matcher import KnowledgeMatcher
import model_flow as flow
from port_auditor import PortAuditor
from verilog_linter import VerilogLinter


class VerilogDBPipelineTests(unittest.TestCase):
    def test_verilogdb_is_populated_and_bilingual(self):
        km = KnowledgeMatcher()
        self.assertGreater(len(km.entries), 1200)
        self.assertTrue(all(e.get("iverilog_verified") for e in km.entries))
        self.assertTrue(all(e.get("spec_vi") for e in km.entries))

    def test_semantic_rag_distinguishes_vietnamese_circuits(self):
        km = KnowledgeMatcher()
        dec, kind1, _, _ = km.search(
            "Tạo module dem_thap_phan, input clk, rst, en và output count 4 bit. Đếm từ 0 đến 9 rồi quay về 0, reset đồng bộ."
        )
        self.assertEqual(kind1, "EXACT")
        self.assertEqual(dec["id"], "vdb_core_dem_thap_phan")

        fifo, kind2, _, _ = km.search("Thiết kế bộ đệm hàng đợi đồng bộ FIFO 8 bit có cờ full và empty.")
        self.assertEqual(kind2, "EXACT")
        self.assertIn("fifo", fifo["module_name"].lower())

    def test_prompt_hygiene_anonymizes_rag_module_names(self):
        examples = [{"id": "rtl_sat_add_7_comb", "rtl": "module rtl_sat_add_7_comb(input [6:0] a, b, output [6:0] y);\nassign y = a + b;\nendmodule"}]
        p = flow.make_prompt("Cộng bão hòa 7 bit", "unit", examples)
        self.assertIn("module ref_example_1", p)
        self.assertNotIn("module rtl_sat_add_7_comb", p)
        self.assertIn("named exactly unit", p)

    def test_linter_detects_inferred_latch_and_sv_normalization(self):
        sv_code = (
            "module demo(input logic sel, input logic [3:0] a, output logic [3:0] y);\n"
            "always_comb begin\n"
            "  if (sel) y = a;\n"
            "end\n"
            "endmodule\n"
        )
        v2001 = VerilogLinter.sanitize_verilog_code(sv_code, normalize_sv=True)
        self.assertNotIn("always_comb", v2001)
        self.assertNotIn("input logic", v2001)
        self.assertIn("output reg", v2001)
        lint = VerilogLinter.lint_check(v2001)
        self.assertTrue(any("inferred latch" in w.lower() for w in lint["warnings"]))

    def test_parameterized_module_bsf_bdf_and_port_audit(self):
        rtl = (
            "module param_adder #(parameter W = 12)(\n"
            "  input wire [W-1:0] a, b,\n"
            "  output wire [W-1:0] sum\n"
            ");\n"
            "assign sum = a + b;\n"
            "endmodule\n"
        )
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            rtl_p = wd / "param_adder.v"
            bsf_p = wd / "param_adder.bsf"
            bdf_p = wd / "sch_param_adder.bdf"
            rtl_p.write_text(rtl, encoding="utf-8")
            gen = BDFGenerator()
            self.assertIsNotNone(gen.generate_bsf_from_rtl(str(rtl_p), str(bsf_p)))
            gen.generate_bdf_from_bsf(str(bsf_p), str(bdf_p))
            spec_ports = [
                {"name": "a", "direction": "input", "width": 12},
                {"name": "b", "direction": "input", "width": 12},
                {"name": "sum", "direction": "output", "width": 12},
            ]
            self.assertTrue(PortAuditor.audit(spec_ports, str(rtl_p), str(bsf_p), str(bdf_p), quiet=True))

    def test_async_reset_contract_detection_and_validation(self):
        plan = {
            "top": "async_ff",
            "behavior": "D-FF với reset bất đồng bộ tích cực mức thấp rst_n",
            "inputs": {"clk": 1, "rst_n": 1, "d": 4},
            "outputs": {"q": 4},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None},
            "cases": [
                {"in": {"rst_n": 0, "d": 9}, "before": {"q": 0}, "out": {"q": 0}},
                {"in": {"rst_n": 1, "d": 9}, "out": {"q": 9}},
            ],
        }
        record_sync_reset(plan, plan["behavior"])
        self.assertEqual(plan["asynchronous_reset"], {"name": "rst_n", "edge": "negedge"})
        validate_contract(plan)

    def test_flywheel_records_repair_pair_without_polluting_kb(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            run = wd / "design-test"
            (run / "attempt-1").mkdir(parents=True)
            (run / "attempt-2").mkdir(parents=True)
            (run / "request.txt").write_text("Mạch đảo bit inv1", encoding="utf-8")
            (run / "attempt-1/response.txt").write_text("module inv1(input a, output y); assign y = a; endmodule\n", encoding="utf-8")
            (run / "attempt-1/verification.log").write_text("SPEC2RTL_FAIL expected=1 actual=0\n", encoding="utf-8")
            good = "module inv1(input a, output y); assign y = ~a; endmodule\n"
            (run / "attempt-2/inv1.v").write_text(good, encoding="utf-8")
            (run / "attempt-2/response.txt").write_text(good, encoding="utf-8")
            summary = {
                "status": "passed",
                "top": "inv1",
                "quartus": "project_only",
                "attempts": [
                    {"attempt": 1, "status": "failed"},
                    {"attempt": 2, "status": "passed"},
                ],
            }
            orig_fw, orig_rp = flywheel.FLYWHEEL_LOG, flywheel.REPAIR_PAIRS
            try:
                flywheel.FLYWHEEL_LOG = wd / "fw.jsonl"
                flywheel.REPAIR_PAIRS = wd / "rp.jsonl"
                res = flywheel.record_verified_run(run, summary, ingest_kb=False)
                self.assertTrue(res["recorded"])
                self.assertEqual(res["repair_pairs"], 1)
                pair = json.loads((wd / "rp.jsonl").read_text(encoding="utf-8").splitlines()[0])
                self.assertIn("assign y = a;", pair["rejected"])
                self.assertIn("assign y = ~a;", pair["chosen"])
            finally:
                flywheel.FLYWHEEL_LOG, flywheel.REPAIR_PAIRS = orig_fw, orig_rp

    def test_parallel_popcount_regression_patches(self):
        # 1. Reconcile miscounted binary testbench vectors from small LLM planner
        broken_plan = {
            "top": "counter_ones",
            "behavior": "Đếm số bit 1 được nhập vào (parallel).",
            "inputs": {"din": 8},
            "outputs": {"result": 4},
            "clock": None,
            "synchronous_reset": None,
            "asynchronous_reset": None,
            "cases": [
                {"in": {"din": 4}, "out": {"result": 2}},  # wrong: 4 (0b100) has 1 bit
                {"in": {"din": 7}, "out": {"result": 4}},  # wrong: 7 (0b111) has 3 bits
                {"in": {"din": 8}, "out": {"result": 4}},  # wrong: 8 (0b1000) has 1 bit
            ],
        }
        self.assertTrue(reconcile_combinational_oracle(broken_plan, "tạo mạch đếm số bit 1 parallel"))
        by_in = {c["in"]["din"]: c["out"]["result"] for c in broken_plan["cases"]}
        self.assertEqual(by_in[4], 1)
        self.assertEqual(by_in[7], 3)
        self.assertEqual(by_in[8], 1)
        self.assertEqual(by_in[255], 8)

        # 2. Structural RAG filter must return ONLY combinational examples when sequential=False
        exs = flow.retrieve("tạo mạch đếm số bit 1\nLatest user requirement: parallel", "counter_ones", 2, sequential=False)
        self.assertTrue(exs)
        for ex in exs:
            self.assertNotIn("posedge", ex["rtl"])
            self.assertNotIn("serial", ex["id"])

        # 3. Linter auto-repairs missing 'end' before 'endfunction'
        broken_fn = (
            "module counter_ones(input [7:0] din, output [3:0] result);\n"
            "function [3:0] cb;\ninput [7:0] x;\nbegin\n  cb = x[0] + x[1];\nendfunction\n"
            "assign result = cb(din);\nendmodule\n"
        )
        fixed = VerilogLinter.sanitize_verilog_code(broken_fn, normalize_sv=True)
        self.assertIn("end\nendfunction", fixed)
        self.assertTrue(VerilogLinter.lint_check(fixed)["valid"])


if __name__ == "__main__":
    unittest.main()
