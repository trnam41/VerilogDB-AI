"""Run with python -m unittest discover -s agent -p test_model_flow.py."""
import json
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import model_flow as flow


GOOD = """module gray_counter_4bit(input clk, input rst, input enable, output [3:0] gray_out);
reg [3:0] n;
always @(posedge clk)
  if (rst) n <= 0;
  else if (enable) n <= n + 1'b1;
assign gray_out = n ^ (n >> 1);
endmodule"""
WRONG = GOOD.replace("n ^ (n >> 1)", "n")


class ModelFlowTests(unittest.TestCase):
    def test_trained_examples_match_function_and_mode(self):
        from trained_examples import example
        self.assertEqual(example("Đổi a từ nhị phân sang Gray, có clk và en", "demo")["id"],
                         "rtl_gray_8_enabled")
        self.assertIsNone(example("UART", "demo"))
        self.assertEqual(example("Cộng bão hòa 16 bit", "demo")["id"], "rtl_sat_add_16_comb")
        self.assertEqual(example("Cộng bão hòa tại giá trị cực đại, ngõ vào 16 bit", "demo")["id"],
                         "rtl_sat_add_16_comb")
        self.assertIsNone(example("cộng bão hòa tại giá trị cực đại", "rtl_sat_add_8_comb"))

    def test_timing_failure_triggers_repair(self):
        from types import SimpleNamespace
        src = "module demo(input a, output y); assign y = a; endmodule"
        slacks = iter(["-0.5", "1.25"])
        def build(folder, top, rtl, sdc, compile_project):
            project = folder / "quartus"
            project.mkdir()
            (project / "demo.sta.summary").write_text("Slack : " + next(slacks))
            return "compiled"
        with tempfile.TemporaryDirectory() as tmp, patch.object(flow, "simulate", return_value=("passed","ok")), \
                patch.object(flow, "export_quartus", side_effect=build):
            run = Path(tmp)
            result = {"attempts": []}
            model = MagicMock(return_value=(src, {}))
            flow.evaluate(result, model, "demo", SimpleNamespace(repairs=1, sdc=True, compile=True),
                          run, run / "tb.v", "demo", "tb_demo")
            self.assertEqual([r["status"] for r in result["attempts"]], ["timing_failed", "passed"])
            self.assertIn("Slack : -0.5", model.call_args.args[0])
            self.assertEqual(result["timing"]["worst_reported_slack_ns"], 1.25)

    def test_api_payload_and_usage(self):
        payload = {"status": "completed", "output": [
            {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": GOOD}]}
        ], "usage": {"input_tokens": 17}}
        with patch.dict(os.environ, OPENAI_API_KEY="unit-test"), patch.object(
            flow, "urlopen", return_value=BytesIO(json.dumps(payload).encode())
        ) as server:
            rtl, usage = flow.api_generate("spec in Vietnamese", "test-model")
        self.assertEqual(rtl, GOOD)
        self.assertEqual(usage["input_tokens"], 17)
        self.assertEqual(json.loads(server.call_args.args[0].data)["input"], "spec in Vietnamese")

    def test_local_adapters(self):
        runtime = MagicMock()
        llm = runtime.Llama.return_value
        llm.create_chat_completion.return_value = {"choices": [{"message": {"content": GOOD}}]}
        llm.return_value = {"choices": [{"text": GOOD.split("module gray_counter_4bit", 1)[1]}]}
        with patch.dict("sys.modules", llama_cpp=runtime):
            for mode in ["qwen-rag", "rtlcoder"]:
                _, generate = flow.local_generator(mode, Path("fixture.gguf"), 8, "gray_counter_4bit")
                text, _ = generate("target")
                self.assertEqual(text, GOOD)
        self.assertEqual(llm.create_chat_completion.call_args.kwargs["messages"][-1]["content"], "target")

    def test_preview_isolation(self):
        with tempfile.TemporaryDirectory() as out:
            with patch.object(flow, "api_generate", side_effect=AssertionError):
                self.assertEqual(flow.main(["--out", out, "--preview"]), 0)
            run, = Path(out).iterdir()
            api, rag, qwen = json.loads((run / "summary.json").read_text())["results"]
            self.assertEqual(api["example_ids"], [])
            self.assertTrue(rag["example_ids"])
            self.assertEqual(rag["example_ids"], qwen["example_ids"])
            self.assertEqual((run / "api-rag/prompt.txt").read_bytes(), (run / "qwen-rag/prompt.txt").read_bytes())
            self.assertNotIn("SPEC2RTL_PASS", (run / "api-rag/prompt.txt").read_text(encoding="utf-8"))

    @unittest.skipUnless(flow.find_iverilog() or flow.find_modelsim(), "requires HDL simulator")
    def test_wrong_gray_code_then_repair(self):
        with tempfile.TemporaryDirectory() as out:
            args = ["--mode", "api-rag", "--out", out, "--sdc",
                    str(flow.ROOT / "benchmarks/testbenches/gray_counter_4bit.sdc")]
            if os.getenv("TEST_QUARTUS_COMPILE") == "1":
                args.append("--compile")
            with patch.object(flow, "api_generate", side_effect=[(WRONG, {}), (GOOD, {})]) as model:
                status = flow.main(args)
            run, = Path(out).iterdir()
            result, = json.loads((run / "summary.json").read_text())["results"]
            logs = [p.read_text(encoding="utf-8")[-1000:] for p in run.rglob("*.log")]
            self.assertEqual(status, 0, (result, logs))
            self.assertEqual([a["status"] for a in result["attempts"]], ["failed", "passed"])
            self.assertIn("SPEC2RTL_FAIL", model.call_args.args[0])
            self.assertTrue((run / "api-rag/quartus/gray_counter_4bit.qpf").is_file())


if __name__ == "__main__":
    unittest.main()
