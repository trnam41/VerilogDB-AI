"""Racing repair candidates, second-reference voting and random stress scenarios (real Icarus runs, scripted LLM)."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "agent", ROOT / "camunda_web"):
    sys.path.insert(0, str(_p))

import design
import flywheel
import model_flow as flow
from design_contract import render_testbench
from eda_finder import find_iverilog
from python_ref_oracle import PYTHON_REF_FOR_HEADER_PLAN, reconcile_python_ref_oracle, second_reference

GOOD_A = "module do_lech(input [3:0] a, input [3:0] b, output [3:0] y);\nassign y = (a > b) ? a - b : b - a;\nendmodule\n"
GOOD_B = GOOD_A.replace("(a > b) ? a - b : b - a", "(b >= a) ? b - a : a - b")
BAD = GOOD_A.replace("(a > b) ? a - b : b - a", "a + b")
REF_RIGHT = "def compute(inp):\n    return {'y': abs(inp['a'] - inp['b'])}\n"
REF_WRONG = "def compute(inp):\n    return {'y': (inp['a'] - inp['b']) & 15}\n"
PROMPT = (
    "Thiet ke mach do_lech tinh do lech tuyet doi giua hai so. Dau vao a (4 bit) va b (4 bit), "
    "dau ra y (4 bit). Mach to hop thuan tuy, y luon la so lon tru so nho."
)
STIMULI = [{"a": 9, "b": 4}, {"a": 4, "b": 9}, {"a": 0, "b": 15}, {"a": 7, "b": 7}, {"a": 15, "b": 1}, {"a": 2, "b": 3}]


def plan_for(ref):
    return {
        "top": "do_lech", "behavior": "Do lech tuyet doi |a-b|",
        "inputs": {"a": 4, "b": 4}, "outputs": {"y": 4},
        "clock": None, "synchronous_reset": None, "asynchronous_reset": None,
        "ref_mode": "combinational", "python_ref": ref, "stimuli": [dict(s) for s in STIMULI],
    }


def second_reply(ref):
    return json.dumps({"ref_mode": "combinational", "handshake": None, "python_ref": ref, "stimuli": STIMULI})


@unittest.skipUnless(find_iverilog(), "needs Icarus Verilog")
class CandidateRaceTests(unittest.TestCase):
    def run_evaluate(self, folder, generate, ref, repairs=2, arbiter=None, oracle_reconciled=True):
        contract = plan_for(ref)
        reconcile_python_ref_oracle(contract, PROMPT)
        contract["oracle_reconciled"] = oracle_reconciled
        tb = folder / "testbench.v"
        tb.write_text(render_testbench(contract), encoding="ascii")
        result = {"attempts": []}
        args = SimpleNamespace(repairs=repairs, sdc=None, compile=False, tb=None)
        with contextlib.redirect_stdout(io.StringIO()):
            flow.evaluate(result, generate, "spec", args, folder, tb, "do_lech", "tb_do_lech", contract=contract, arbiter=arbiter)
        return result, contract

    def test_race_takes_first_passing_candidate_without_waiting(self):
        def generate(prompt, temperature=0.0, adapter_scale=1.0):
            if temperature == 0.0:
                return BAD, {}
            if adapter_scale == 0.0:  # clean rewrite: quick and right
                return GOOD_A, {}
            time.sleep(8)
            return BAD, {}

        generate.parallel = 3
        # The slow losers may still hold their folder when the test ends.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            started = time.monotonic()
            result, _ = self.run_evaluate(Path(d), generate, REF_RIGHT)
            self.assertLess(time.monotonic() - started, 7)
            self.assertEqual([a["status"] for a in result["attempts"]], ["failed", "passed"])
            self.assertEqual(result["attempts"][1]["candidates"], {"started": 3, "finished": ["passed"]})
            self.assertIn("(a > b)", (Path(d) / "attempt-2/do_lech.v").read_text(encoding="utf-8"))

    def test_racing_is_on_only_for_a_real_vllm_server(self):
        """Drives the actual HTTP client: 3 overlapping requests on vLLM, serial on the lab API."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        import local_api

        seen = {"now": 0, "peak": 0}
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            owner = "vllm"

            def reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply({"data": [{"id": "rtl", "owned_by": self.owner}]})

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    seen["now"] += 1
                    seen["peak"] = max(seen["peak"], seen["now"])
                time.sleep(0.5)
                with lock:
                    seen["now"] -= 1
                text = GOOD_A if req["model"] == "Qwen/Qwen2.5-Coder-14B-Instruct" else BAD
                self.reply({"choices": [{"message": {"content": text}}]})

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            for owner, width, peak in (("vllm", 3, 3), ("tklls", 1, 1)):
                Handler.owner = owner
                seen["peak"] = 0
                env = {"TKLLS_REMOTE_URL": url, "TKLLS_PARALLEL": ""}
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, patch.dict(os.environ, env), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with local_api.serve(None, 0, Path(d)) as chat:
                        self.assertEqual(chat.parallel, width)

                        def rtl(q, temperature=0.0, adapter_scale=1.0):
                            return chat(q, "sys", temperature=temperature, adapter_scale=adapter_scale)

                        rtl.parallel = chat.parallel
                        result, _ = self.run_evaluate(Path(d), rtl, REF_RIGHT)
                self.assertEqual((result["status"], seen["peak"]), ("passed", peak))
                # The fix comes from the base-model route: round 2 when raced, round 3 when serial.
                self.assertEqual(len(result["attempts"]), 2 if width == 3 else 3)
                time.sleep(0.6)  # let abandoned requests drain before the next server role
        finally:
            server.shutdown()
            server.server_close()

    def test_race_survives_one_dead_request_and_reports_total_failure(self):
        def generate(prompt, temperature=0.0, adapter_scale=1.0):
            if adapter_scale == 0.0:
                return GOOD_A, {}
            raise ValueError("HTTP 500")

        with tempfile.TemporaryDirectory() as d:
            tb = Path(d) / "tb.v"
            contract = plan_for(REF_RIGHT)
            reconcile_python_ref_oracle(contract)
            tb.write_text(render_testbench(contract), encoding="ascii")
            for name, variants, ok in (("a", [("p", .2, .5), ("p", .3, 0.0)], True), ("b", [("p", .2, .5)] * 2, False)):
                attempt = Path(d) / name
                attempt.mkdir()
                if ok:
                    best, _ = flow.race_candidates(generate, variants, attempt, "do_lech", tb, "tb_do_lech", contract)
                    self.assertEqual(best["status"], "passed")
                else:
                    with self.assertRaisesRegex(ValueError, "HTTP 500"):
                        flow.race_candidates(generate, variants, attempt, "do_lech", tb, "tb_do_lech", contract)

    def test_second_reference_overturns_a_wrong_model_written_oracle(self):
        replies = iter([GOOD_A, GOOD_B])
        contract = plan_for(REF_WRONG)
        reconcile_python_ref_oracle(contract)
        arbiter = lambda: second_reference(contract, PROMPT, lambda q, ins, obj, temperature: (second_reply(REF_RIGHT), {}))
        with tempfile.TemporaryDirectory() as d:
            result, _ = self.run_evaluate(Path(d), lambda p, **kw: (next(replies), {}), REF_WRONG, arbiter=arbiter)
            self.assertEqual(result["status"], "passed")
            self.assertEqual(result["adjudicated"], "second_reference_vote")
            saved = json.loads((Path(d) / "contract.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["cases"][1]["out"], {"y": 5})
            self.assertTrue((Path(d) / "vote/testbench-rejected.v").is_file())
            # Attempts judged by the wrong oracle must never become training pairs.
            info = flywheel.record_verified_run(Path(d), {**result, "top": "do_lech"}, contract=saved)
            self.assertEqual(info, {"recorded": False, "ingested_to_kb": False, "repair_pairs": 0})

    def test_vote_never_passes_wrong_rtl(self):
        contract = plan_for(REF_RIGHT)
        reconcile_python_ref_oracle(contract)
        other_bad = BAD.replace("a + b", "a ^ b")
        for second, verdict in ((REF_RIGHT, "agrees_with_first"), (REF_WRONG, "unresolved"), ("import os", "unavailable")):
            replies = iter([BAD, other_bad, BAD])
            arbiter = lambda: second_reference(contract, PROMPT, lambda q, ins, obj, temperature: (second_reply(second), {}))
            with tempfile.TemporaryDirectory() as d:
                result, _ = self.run_evaluate(Path(d), lambda p, **kw: (next(replies), {}), REF_RIGHT, arbiter=arbiter)
                self.assertEqual((result["status"], result["reference_vote"]), ("failed", verdict))

    def test_racing_does_not_loosen_the_unverified_consensus_rule(self):
        def generate(prompt, temperature=0.0, adapter_scale=1.0):
            # 7 samples, four different wrong outputs on the first case: some repeat, none has a majority.
            wrong = {0.0: "a + b", 0.35: "~(a ^ b)", 0.55: "a & b"}.get(temperature, "~a + (b ^ b)")
            return BAD.replace("a + b", wrong), {}

        generate.parallel = 3
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            result, _ = self.run_evaluate(Path(d), generate, REF_RIGHT, oracle_reconciled=False)
            self.assertEqual((result["status"], result.get("adjudicated")), ("failed", None))

    def test_wrong_model_formula_is_cross_checked_and_hand_vectors_are_never_used(self):
        hand = plan_for(REF_RIGHT)
        hand = {k: v for k, v in hand.items() if k not in ("ref_mode", "python_ref", "stimuli")}
        hand["cases"] = [{"in": s, "out": {"y": (s["a"] - s["b"]) & 15}} for s in STIMULI]
        formula = {**hand, "oracle": {"y": "a - b"}}
        import job_store
        import worker

        # Hand rows give way to an executed reference while planning, so good RTL needs no repair round.
        for plan, rtl, ok, retries in ((hand, GOOD_A, True, 0), (formula, GOOD_A, True, 1), (hand, BAD, False, 3)):
            calls = []

            def generate(q, ins=None, obj=False, adapter_scale=1.0, temperature=0.0):
                if ins == PYTHON_REF_FOR_HEADER_PLAN:
                    calls.append(1)
                    return second_reply(REF_RIGHT), {}
                return (json.dumps(plan) if obj else rtl), {}

            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, patch.dict(
                os.environ, {"CAMUNDA_JOBS_DIR": str(Path(d) / "jobs"), "CAMUNDA_RUNS_DIR": str(Path(d) / "runs")}
            ):
                job_store.create_job("x", PROMPT, engine_mode="embedded_bpmn")
                final = worker.run_embedded_workflow("x", PROMPT, generator_override=generate)
                self.assertEqual((final["passed"], final["retry_count"], len(calls)), (ok, retries, 1), final)
                self.assertNotEqual(final["verification_badge"], "Deterministic Oracle")

    def test_supplied_testbench_is_never_overruled(self):
        import job_store
        import worker

        header = {**{k: v for k, v in plan_for("").items() if k not in ("ref_mode", "python_ref", "stimuli")}, "cases": []}
        tb = ("module tb; reg [3:0] a, b; wire [3:0] y; do_lech u(.a(a), .b(b), .y(y)); initial begin a = 4; b = 9; #1;\n"
              'if (y !== 4\'d11) $display("SPEC2RTL_FAIL"); else $display("SPEC2RTL_PASS"); $finish; end endmodule\n')

        def generate(q, ins=None, obj=False, adapter_scale=1.0, temperature=0.0):
            self.assertNotEqual(ins, PYTHON_REF_FOR_HEADER_PLAN)
            return (json.dumps(header) if obj else GOOD_A), {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, patch.dict(
            os.environ, {"CAMUNDA_JOBS_DIR": str(Path(d) / "jobs"), "CAMUNDA_RUNS_DIR": str(Path(d) / "runs")}
        ):
            job_store.create_job("x", PROMPT, engine_mode="embedded_bpmn")
            final = worker.run_embedded_workflow("x", PROMPT, generator_override=generate, custom_tb=tb, tb_top="tb")
            self.assertFalse(final["passed"])
            self.assertEqual(final["testbench_mode"], "supplied")

    def test_vote_rejects_rtl_that_only_matches_the_planned_rows(self):
        lucky = GOOD_A.replace("assign y =", "assign y = (a > 4'd9 && a < 4'd15) ? 4'd0 :")
        contract = plan_for(REF_WRONG)
        reconcile_python_ref_oracle(contract)
        arbiter = lambda: second_reference(contract, PROMPT, lambda q, ins, obj, temperature: (second_reply(REF_RIGHT), {}))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.v").write_text(lucky, encoding="utf-8")
            won, _, verdict = flow.vote_second_reference(contract, [Path(d) / "x.v"], Path(d), "do_lech", "tb_do_lech", arbiter)
            self.assertEqual((won, verdict), (None, "unresolved"))

    def test_request_rules_beat_planner_mistakes(self):
        from benchmark_suite_15 import CIRCUITS_15

        spec = {c["top"]: c for c in CIRCUITS_15}
        seq = {"clock": {"name": "clk", "edge": "posedge", "mhz": None}, "synchronous_reset": "rst", "cases": []}
        plans = {
            "bcd_to_excess3": {
                "inputs": {"bcd": 4}, "outputs": {"excess3": 4}, "clock": None, "synchronous_reset": None,
                "oracle": {"excess3": "bcd + 3"}, "cases": [{"in": {"bcd": i}, "out": {"excess3": 0}} for i in range(16)]},
            "fifo_syn": {
                "inputs": {"clk": 1, "rst": 1, "wr_en": 1, "rd_en": 1, "din": 8}, "outputs": {"dout": 8, "full": 1, "empty": 1}, **seq},
        }
        for top, plan in plans.items():
            calls = []

            def generate(q, ins, obj, temperature=0.0):
                calls.append(ins)
                return json.dumps({"top": top, "behavior": "theo de bai", **plan}), {}

            with tempfile.TemporaryDirectory() as d:
                got, _ = design.plan_design(spec[top]["prompt"], generate, Path(d), {"planning_usage": []})
            self.assertEqual(len(calls), 1, top)
            self.assertEqual(set(got["inputs"]), set(plan["inputs"]))
            if top == "bcd_to_excess3":
                self.assertEqual({c["in"]["bcd"]: c["out"]["excess3"] for c in got["cases"]},
                                 {i: i + 3 if i < 10 else 0 for i in range(16)})
            else:
                self.assertTrue(got["oracle_reconciled"])

    def test_endless_loop_is_cut_short_only_for_generated_benches(self):
        contract = plan_for(REF_RIGHT)
        reconcile_python_ref_oracle(contract)
        limits = []

        def fake_command(step, folder, timeout):
            limits.append(timeout)
            return 0, "SPEC2RTL_PASS"

        with tempfile.TemporaryDirectory() as d, patch.object(flow, "command", fake_command):
            for bench in (render_testbench(contract), 'module tb; initial $display("SPEC2RTL_PASS"); endmodule'):
                (Path(d) / "tb.v").write_text(bench, encoding="ascii")
                self.assertEqual(flow.simulate(Path(d), "x.v", "tb.v", "tb")[0], "passed")
        self.assertEqual(limits, [15, 15, 60, 60])

    def test_stress_rows_expose_a_bug_the_planned_rows_miss(self):
        plan = {
            "top": "tich_luy", "behavior": "Cong don din khi en=1, reset dong bo ve 0",
            "inputs": {"clk": 1, "rst": 1, "en": 1, "din": 4}, "outputs": {"acc": 8},
            "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "synchronous_reset": "rst",
            "ref_mode": "sequential",
            "python_ref": (
                "def step(state, inp):\n    q = state.get('q', 0)\n    if inp['rst']: q = 0\n"
                "    elif inp['en']: q = (q + inp['din']) & 255\n    state['q'] = q\n    return {'acc': q}\n"
            ),
            "stimuli": [{"rst": 1, "en": 0, "din": 0}, {"rst": 0, "en": 1, "din": 3}, {"rst": 0, "en": 1, "din": 5}],
        }
        reconcile_python_ref_oracle(plan)
        good = (
            "module tich_luy(input clk, input rst, input en, input [3:0] din, output reg [7:0] acc);\n"
            "always @(posedge clk) if (rst) acc <= 8'd0; else if (en) acc <= acc + din;\nendmodule\n"
        )
        ignores_enable = good.replace("else if (en) acc", "else acc")
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            (wd / "tb.v").write_text(render_testbench(plan), encoding="ascii")
            for code, warns in ((good, False), (ignores_enable, True)):
                (wd / "x.v").write_text(code, encoding="ascii")
                status, log = flow.simulate(wd, "x.v", "tb.v", "tb_tich_luy")
                self.assertEqual((status, "SPEC2RTL_WARN" in log), ("passed", warns), log)

    def test_stress_rows_ignore_unwritten_memory_and_partial_references(self):
        ram = {
            "top": "ram_nho", "behavior": "RAM 16x4 dong bo", "inputs": {"clk": 1, "we": 1, "addr": 4, "din": 4},
            "outputs": {"dout": 4}, "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "ref_mode": "sequential",
            "python_ref": (
                "def step(state, inp):\n    out = state.get(inp['addr'], 0)\n"
                "    if inp['we']:\n        state[inp['addr']] = inp['din']\n        out = inp['din']\n    return {'dout': out}\n"
            ),
            "stimuli": [{"we": 1, "addr": 2, "din": 9}, {"we": 0, "addr": 2, "din": 0}],
        }
        reconcile_python_ref_oracle(ram)
        self.assertGreater(len(ram["cases"]), 2)
        rtl = (
            "module ram_nho(input clk, input we, input [3:0] addr, input [3:0] din, output reg [3:0] dout);\n"
            "reg [3:0] mem [0:15];\nalways @(posedge clk) if (we) begin mem[addr] <= din; dout <= din; end else dout <= mem[addr];\nendmodule\n"
        )
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tb.v").write_text(render_testbench(ram), encoding="ascii")
            (Path(d) / "x.v").write_text(rtl, encoding="ascii")
            status, log = flow.simulate(Path(d), "x.v", "tb.v", "tb_ram_nho")
            self.assertEqual((status, "SPEC2RTL_WARN" in log), ("passed", False), log)

        partial = plan_for("def compute(inp):\n    t = {9: 5, 4: 5, 0: 15, 7: 0, 15: 14, 2: 1}\n    return {'y': t[inp['a']]}\n")
        reconcile_python_ref_oracle(partial)
        self.assertEqual(len(partial["cases"]), len(STIMULI))

    def test_cli_and_web_pass_a_new_circuit_whose_first_oracle_is_wrong(self):
        import job_store
        import worker

        def fake_llm():
            rtl = iter([GOOD_A, GOOD_B, GOOD_A])

            def generate(q, ins=None, obj=False, adapter_scale=1.0, temperature=0.0):
                if ins == PYTHON_REF_FOR_HEADER_PLAN:
                    return second_reply(REF_RIGHT), {}
                return (json.dumps(plan_for(REF_WRONG)) if obj else next(rtl)), {}

            return generate

        with tempfile.TemporaryDirectory() as d:
            generate = fake_llm()
            with patch.object(design, "serve", return_value=contextlib.nullcontext(generate)), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = design.main(["--mode", "qwen-rag", "--prompt", PROMPT, "--project-only", "--out", d])
            summary = json.loads(next(Path(d).glob("design-*/summary.json")).read_text(encoding="utf-8"))
            self.assertEqual((code, summary["status"], summary["adjudicated"]), (0, "passed", "second_reference_vote"))

        for width in (1, 3):
            generate = fake_llm()
            generate.parallel = width
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, patch.dict(
                os.environ, {"CAMUNDA_JOBS_DIR": str(Path(d) / "jobs"), "CAMUNDA_RUNS_DIR": str(Path(d) / "runs")}
            ):
                if width == 3:  # racing needs an endless supply of replies
                    generate = self._endless(generate)
                job_store.create_job("vote", PROMPT, engine_mode="embedded_bpmn")
                final = worker.run_embedded_workflow("vote", PROMPT, generator_override=generate)
                self.assertTrue(final["passed"], final)
                self.assertEqual(final["oracle_source"], "python_ref_vote")
                self.assertIn("bác bỏ", final["verification_warning"])

    @staticmethod
    def _endless(inner):
        def generate(q, ins=None, obj=False, adapter_scale=1.0, temperature=0.0):
            if obj:
                return inner(q, ins, obj)
            return (GOOD_B if temperature else GOOD_A), {}

        generate.parallel = 3
        return generate


if __name__ == "__main__":
    unittest.main()
