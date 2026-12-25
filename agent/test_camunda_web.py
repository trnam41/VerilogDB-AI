"""Unit and integration tests for camunda_web (Domain Guard, EDA discovery, Dual-Mode BPMN, FastAPI)."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agent"
WEB_DIR = ROOT / "camunda_web"
for p in (str(ROOT), str(AGENT_DIR), str(WEB_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from spec_analyzer import SpecAnalyzer
import eda_env
import job_store
import worker


class TestDomainGuard(unittest.TestCase):
    def test_rejects_analog_phy_irrelevant(self):
        cases = [
            ("Thiết kế mạch op-amp khuếch đại vi sai analog băng thông rộng", "ANALOG_AMS"),
            ("Design a 16Gbps PCIe PHY SerDes transceiver macro", "HIGH_SPEED_PHY"),
            ("Hướng dẫn công thức nấu phở bò Hà Nội ngon chuẩn vị", "IRRELEVANT_INPUT"),
        ]
        for text, expected_cat in cases:
            analyzer = SpecAnalyzer(text)
            rejected, cat, reason = analyzer.check_unsupported_domain()
            self.assertTrue(rejected, f"Should reject: {text}")
            self.assertEqual(cat, expected_cat)
            self.assertTrue(bool(reason))

    def test_accepts_valid_digital_specs(self):
        prompts = [
            "Thiết kế bộ đếm lên xuống 4-bit có clk, rst đồng bộ, en và up",
            "Thiết kế bộ nhớ FIFO đồng bộ 8x8 với wr_en, rd_en",
            "Chuyển đổi mã BCD 4-bit sang Excess-3",
            "Design 4-bit shift-and-add multiplier with start and done signals",
            "Phát hiện sườn lên pulse detector với clk và in",
        ]
        for text in prompts:
            analyzer = SpecAnalyzer(text)
            rejected, cat, _ = analyzer.check_unsupported_domain()
            self.assertFalse(rejected, f"Should accept '{text}', got {cat}")


class TestEdaEnvAndJobStore(unittest.TestCase):
    def test_setup_eda_path_discovers_iverilog(self):
        tools = eda_env.setup_eda_path()
        self.assertTrue(tools.get("iverilog"), f"Expected iverilog on machine, got {tools}")
        self.assertTrue(tools.get("vvp"), f"Expected vvp on machine, got {tools}")

    def test_job_store_crud_and_secret_scrubbing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CAMUNDA_JOBS_DIR": tmp}):
                job_store.create_job(
                    "job_old",
                    "prompt old",
                    backend_mode="openai_api",
                    api_key="sk-secret-must-not-save",
                )
                job_store.create_job("job_new", "prompt new", module_name="counter_4bit")
                j_old = job_store.get_job("job_old")
                self.assertIsNotNone(j_old)
                self.assertNotIn("api_key", j_old)
                raw_json = (Path(tmp) / "job_old.json").read_text(encoding="utf-8")
                self.assertNotIn("sk-secret-must-not-save", raw_json)

                job_store.update_job("job_new", current_step="Task_AnalyzeSpec", passed=True)
                listing = job_store.list_jobs(limit=10)
                self.assertEqual(len(listing), 2)
                ids = {x["job_id"] for x in listing}
                self.assertEqual(ids, {"job_old", "job_new"})


class TestEmbeddedBpmnWorkflow(unittest.TestCase):
    def test_embedded_domain_guard_rejects_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = str(Path(tmp) / "jobs")
            runs_dir = str(Path(tmp) / "runs")
            with patch.dict(os.environ, {"CAMUNDA_JOBS_DIR": jobs_dir, "CAMUNDA_RUNS_DIR": runs_dir}):
                prompt = "Thiết kế op-amp analog khuếch đại vi sai"
                job_store.create_job("rej1", prompt, engine_mode="embedded_bpmn")
                res = worker.run_embedded_workflow("rej1", prompt)
                self.assertTrue(res.get("rejected"))
                saved = job_store.get_job("rej1")
                self.assertEqual(saved["status"], "rejected")
                self.assertEqual(saved["current_step"], "EndEvent_Rejected")
                self.assertEqual(saved["category"], "ANALOG_AMS")

    def test_embedded_full_5_stage_repair_loop_and_quartus_wave(self):
        prompt = (
            "Thiết kế bộ đếm lên 4-bit mini_up_cnt tại cạnh lên clk 50 MHz, "
            "reset đồng bộ rst=1 đưa q [3:0] về 0, en=1 thì tăng q thêm 1."
        )
        plan_json = json.dumps(
            {
                "top": "mini_up_cnt",
                "behavior": "4-bit synchronous up counter with active-high sync reset",
                "inputs": {"clk": 1, "rst": 1, "en": 1},
                "outputs": {"q": 4},
                "clock": {"name": "clk", "edge": "posedge", "mhz": 50},
                "synchronous_reset": "rst",
                "cases": [
                    {"in": {"rst": 1, "en": 0}, "out": {"q": 0}},
                    {"in": {"rst": 0, "en": 1}, "out": {"q": 1}},
                    {"in": {"rst": 0, "en": 1}, "out": {"q": 2}},
                    {"in": {"rst": 0, "en": 0}, "out": {"q": 2}},
                ],
            }
        )
        broken_rtl = """module mini_up_cnt(
    input wire clk,
    input wire rst,
    input wire en,
    output reg [3:0] q
);
always @(posedge clk) begin
    if (rst) q <= 4'd0;
    else if (en) q <= 4'd0;
end
endmodule
"""
        fixed_rtl = """module mini_up_cnt(
    input wire clk,
    input wire rst,
    input wire en,
    output reg [3:0] q
);
always @(posedge clk) begin
    if (rst) q <= 4'd0;
    else if (en) q <= q + 4'd1;
end
endmodule
"""
        calls = {"gen": 0}

        def fake_generate(prompt_arg, instructions="", json_output=False, adapter_scale=1.0, temperature=0.0):
            if json_output:
                return plan_json, {"total_tokens": 50}
            calls["gen"] += 1
            if calls["gen"] == 1:
                return f"```verilog\n{broken_rtl}```", {"total_tokens": 60}
            return f"```verilog\n{fixed_rtl}```", {"total_tokens": 60}

        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = str(Path(tmp) / "jobs")
            runs_dir = str(Path(tmp) / "runs")
            with patch.dict(os.environ, {"CAMUNDA_JOBS_DIR": jobs_dir, "CAMUNDA_RUNS_DIR": runs_dir}):
                job_store.create_job("cnt1", prompt, engine_mode="embedded_bpmn")
                final = worker.run_embedded_workflow(
                    "cnt1", prompt, generator_override=fake_generate
                )

                self.assertEqual(final["status"], "completed")
                self.assertTrue(final["passed"])
                self.assertEqual(final["retry_count"], 1)
                self.assertEqual(final["current_step"], "EndEvent_Completed")
                self.assertIn("Task_AnalyzeSpec", final["steps_history"])
                self.assertIn("Task_GenerateVerilog", final["steps_history"])
                self.assertIn("Task_VerifyEDA", final["steps_history"])
                self.assertIn("Task_ReflectionRepair", final["steps_history"])
                self.assertIn("Task_GenerateDiagrams", final["steps_history"])

                # Waveform parsed from real Icarus VCD
                self.assertTrue(final["vcd_path"] and os.path.isfile(final["vcd_path"]))
                wf = final["waveform_data"]
                self.assertIsInstance(wf, dict)
                self.assertGreater(len(wf.get("signals") or []), 0)

                # Mermaid block + Quartus project assets + PPA metrics
                self.assertIn("flowchart LR", final["mermaid_block"])
                q_dir = Path(final["quartus_dir"])
                self.assertTrue((q_dir / "mini_up_cnt.qpf").is_file())
                self.assertTrue((q_dir / "mini_up_cnt.qsf").is_file())
                self.assertTrue((q_dir / "constraints.sdc").is_file())
                self.assertTrue((q_dir / "mini_up_cnt.bsf").is_file())
                self.assertTrue((q_dir / "sch_mini_up_cnt.bdf").is_file())
                self.assertTrue((q_dir / "Waveform.vwf").is_file())
                self.assertIsNotNone(final["ppa"])
                self.assertIsNotNone(final["elapsed_sec"])


class TestFastApiEndpoints(unittest.TestCase):
    def test_fastapi_endpoints_and_zip_download(self):
        try:
            from fastapi.testclient import TestClient
            import app as web_app
        except ImportError as exc:
            self.skipTest(f"FastAPI/TestClient unavailable: {exc}")

        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = str(Path(tmp) / "jobs")
            runs_dir = str(Path(tmp) / "runs")
            with patch.dict(
                os.environ,
                {
                    "CAMUNDA_JOBS_DIR": jobs_dir,
                    "CAMUNDA_RUNS_DIR": runs_dir,
                    "CAMUNDA_ENGINE_MODE": "embedded",
                },
            ):
                # Pre-create a completed artifact set for ZIP download checks cleanly
                q_dir = Path(runs_dir) / "web-demo1" / "quartus"
                q_dir.mkdir(parents=True)
                (Path(runs_dir) / "web-demo1" / "contract.json").write_text('{"top":"mod_a"}', encoding="utf-8")
                (q_dir / "mod_a.qpf").write_text('PROJECT_REVISION = "mod_a"\n', encoding="ascii")
                vcd_file = Path(runs_dir) / "web-demo1" / "mod_a.vcd"
                vcd_file.write_text("$timescale 1ns $end\n#0\n", encoding="utf-8")

                with patch.object(web_app, "run_embedded_workflow", return_value={"status": "completed"}):
                    with TestClient(web_app.app) as client:
                        r_idx = client.get("/")
                        self.assertEqual(r_idx.status_code, 200)
                        self.assertIn("Spec2RTL 14B", r_idx.text)

                        r_health = client.get("/api/health")
                        self.assertEqual(r_health.status_code, 200)
                        h = r_health.json()
                        self.assertEqual(h["engine_mode"], "embedded_bpmn")
                        self.assertTrue(h["tools"]["iverilog"])

                        r_up = client.post(
                            "/api/upload-spec",
                            files={"file": ("my_spec.txt", b"module test(input clk, output reg q);", "text/plain")},
                        )
                        self.assertEqual(r_up.status_code, 200)
                        self.assertIn("module test", r_up.json()["text"])

                        r_gen = client.post(
                            "/api/generate",
                            json={
                                "prompt": "Thiết kế bộ đếm lên 4-bit clk rst q",
                                "engine_mode": "embedded",
                            },
                        )
                        self.assertEqual(r_gen.status_code, 200)
                        gen_data = r_gen.json()
                        self.assertEqual(gen_data["engine_mode"], "embedded_bpmn")
                        jid = gen_data["job_id"]

                        r_jobs = client.get("/api/jobs")
                        self.assertEqual(r_jobs.status_code, 200)
                        self.assertTrue(any(j["job_id"] == jid for j in r_jobs.json()["jobs"]))

                        # Populate job with artifacts & test bundle download
                        job_store.update_job(
                            jid,
                            module_name="mod_a",
                            verilog_code="module mod_a(input a, output b); assign b = a; endmodule\n",
                            testbench_code="module tb_mod_a; endmodule\n",
                            run_dir=str(Path(runs_dir) / "web-demo1"),
                            quartus_dir=str(q_dir),
                            vcd_path=str(vcd_file),
                            passed=True,
                            status="completed",
                        )

                        r_stat = client.get(f"/api/status/{jid}")
                        self.assertEqual(r_stat.status_code, 200)
                        self.assertEqual(r_stat.json()["module_name"], "mod_a")

                        r_v = client.get(f"/api/download/{jid}/verilog")
                        self.assertEqual(r_v.status_code, 200)
                        self.assertIn("module mod_a", r_v.text)

                        r_zip = client.get(f"/api/download/{jid}/all")
                        self.assertEqual(r_zip.status_code, 200)
                        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                            names = set(zf.namelist())
                        self.assertIn("src/mod_a.v", names)
                        self.assertIn("sim/tb_mod_a.v", names)
                        self.assertIn("sim/mod_a.vcd", names)
                        self.assertIn("contract.json", names)
                        self.assertIn("quartus/mod_a/mod_a.qpf", names)


def square_circuit(cycles, prompt_cycles):
    """A start/done squarer that takes `cycles` clocks, and a request naming `prompt_cycles`."""
    prompt = (
        "Thiết kế module binh_phuong tuần tự tại cạnh lên clk, reset đồng bộ rst, ngõ vào start và x 4 bit, ngõ ra y 8 bit và done. "
        f"start=1 thì tính y = x*x, done lên 1 trong 1 chu kỳ sau đúng {prompt_cycles} chu kỳ."
    )
    plan = {
        "top": "binh_phuong", "behavior": "y = x*x, done bao xong", "inputs": {"clk": 1, "rst": 1, "start": 1, "x": 4},
        "outputs": {"y": 8, "done": 1}, "clock": {"name": "clk", "edge": "posedge", "mhz": None}, "synchronous_reset": "rst",
        "ref_mode": "handshake", "handshake": {"start": "start", "done": "done", "max_latency": 16},
        "python_ref": "def compute(inp):\n    return {'y': inp['x'] * inp['x']}\n", "stimuli": [{"x": v} for v in (3, 7, 15, 0)],
    }
    rtl = f"""module binh_phuong(input clk, input rst, input start, input [3:0] x, output reg [7:0] y, output reg done);
reg [3:0] n; reg [3:0] v;
always @(posedge clk) begin
    done <= 1'b0;
    if (rst) begin y <= 8'd0; n <= 4'd0; v <= 4'd0; end
    else if (start) begin v <= x; n <= 4'd{cycles}; end
    else if (n != 4'd0) begin n <= n - 4'd1; if (n == 4'd1) begin y <= v * v; done <= 1'b1; end end
end
endmodule
"""
    return prompt, plan, rtl


class TestReviewAndHonestVerdict(unittest.TestCase):
    def run_job(self, prompt, plan, rtl):
        def generate(q, ins="", json_output=False, adapter_scale=1.0, temperature=0.0):
            return (json.dumps(plan) if json_output else rtl), {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.dict(
            os.environ, {"CAMUNDA_JOBS_DIR": str(Path(tmp) / "jobs"), "CAMUNDA_RUNS_DIR": str(Path(tmp) / "runs")}
        ):
            job_store.create_job("v", prompt, engine_mode="embedded_bpmn")
            return worker.run_embedded_workflow("v", prompt, generator_override=generate)

    def test_pass_is_only_verified_with_computed_values_and_the_stated_latency(self):
        final = self.run_job(*square_circuit(4, 4))
        self.assertEqual((final["passed"], final["verified"], final["done_latency"]), (True, True, "4"), final["sim_log"])
        final = self.run_job(*square_circuit(9, 4))
        self.assertEqual((final["passed"], final["verified"]), (True, False))
        self.assertIn("Đề ghi 4 chu kỳ nhưng done lên sau 9 chu kỳ", final["verification_warning"])
        self.assertIn("Chưa kiểm chứng", final["step_label"])

        prompt, plan, rtl = square_circuit(4, 4)
        final = self.run_job(prompt, {k: v for k, v in plan.items() if k not in ("python_ref", "ref_mode", "handshake", "stimuli")}, rtl)
        self.assertEqual((final["passed"], final["verified"], final["testbench_mode"]), (True, False, "smoke_vectors"))

        # The planner insists on a combinational circuit although the request is sequential.
        comb = {"top": "nhan", "behavior": "p = a*b", "inputs": {"a": 4, "b": 4}, "outputs": {"p": 8}, "clock": None,
                "oracle": {"p": "a * b"}, "cases": [{"in": {"a": 3, "b": 5}, "out": {"p": 15}}]}
        final = self.run_job("Thiết kế mạch nhân cộng dịch phải không dấu 4-bit", comb,
                             "module nhan(input [3:0] a, input [3:0] b, output [7:0] p); assign p = a * b; endmodule")
        self.assertEqual((final["passed"], final["verified"]), (True, False))
        self.assertIn("mạch tuần tự", final["verification_warning"])

    def test_stated_cycles_ignores_pulse_widths_and_limits(self):
        for text, cycles in (("done lên 1 chu kỳ sau 4 chu kỳ", 4), ("tối đa 16 chu kỳ", None), ("3 chu kỳ xanh, 2 chu kỳ đỏ", None),
                             ("finishes in 8 clock cycles", 8), ("within 8 cycles", None), ("bộ cộng 8 bit", None)):
            self.assertEqual(worker._stated_cycles(text), cycles, text)

    def test_sequential_contract_rejects_rtl_without_a_clocked_block(self):
        contract = {"clock": {"name": "clk", "edge": "posedge"}}
        lint = worker.VerilogLinter.lint_check
        fake = "module m(input clk, input a, output y); assign y = a & clk; endmodule"
        real = "module m(input clk, input rst_n, input a, output reg y); always @(posedge clk or negedge rst_n) if (!rst_n) y <= 0; else y <= a; endmodule"
        self.assertFalse(lint(fake, contract=contract)["valid"])
        self.assertTrue(lint(fake)["valid"])
        self.assertTrue(lint(real, contract=contract)["valid"])

    def test_web_waits_for_approval_then_builds_the_reviewed_plan(self):
        try:
            from fastapi.testclient import TestClient
            import app as web_app
        except ImportError as exc:
            self.skipTest(f"FastAPI/TestClient unavailable: {exc}")
        import time

        prompt, plan, rtl = square_circuit(4, 4)
        planned = []

        def generate(q, ins="", json_output=False, adapter_scale=1.0, temperature=0.0):
            if json_output:
                planned.append(q)
            return (json.dumps(plan) if json_output else rtl), {}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.dict(os.environ, {
            "CAMUNDA_JOBS_DIR": str(Path(tmp) / "jobs"), "CAMUNDA_RUNS_DIR": str(Path(tmp) / "runs"), "CAMUNDA_ENGINE_MODE": "embedded",
        }), patch.object(worker, "resolve_backend", return_value=("fake", generate)), TestClient(web_app.app) as client:
            def wait(job_id, busy):
                for _ in range(300):
                    job = client.get(f"/api/status/{job_id}").json()
                    if job["status"] not in busy:
                        return job
                    time.sleep(0.1)
                self.fail(job["status"])

            job_id = client.post("/api/generate", json={"prompt": prompt, "review": True}).json()["job_id"]
            job = wait(job_id, ("queued", "running"))
            self.assertEqual((job["status"], job["verilog_code"]), ("awaiting_review", ""))
            self.assertEqual(job["plan_review"]["inputs"], plan["inputs"])
            self.assertEqual(job["plan_review"]["samples"][0], {"in": {"x": 3}, "out": {"y": 9}})

            again = client.post("/api/generate", json={"prompt": "", "job_id": job_id})
            self.assertEqual((again.status_code, again.json().get("job_id")), (200, job_id))
            self.assertEqual(client.post("/api/generate", json={"prompt": "", "job_id": job_id}).status_code, 409)
            job = wait(job_id, ("queued", "running"))
            self.assertEqual((job["status"], job["verified"], len(planned)), ("completed", True, 1), job["step_label"])
            self.assertEqual(client.post("/api/generate", json={"prompt": "", "job_id": "nope"}).status_code, 404)


class TestSaasAndCloudProviders(unittest.TestCase):
    def test_cloud_provider_auto_detection_and_headers(self):
        from urllib.error import HTTPError

        # Auto-detection prefers GEMINI_API_KEY and never leaks key value
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "AIza-fake-gemini-key",
                "GROQ_API_KEY": "",
                "OPENROUTER_API_KEY": "",
                "DEEPSEEK_API_KEY": "",
                "OPENAI_API_KEY": "",
                "LLM_API_KEY": "",
                "LLM_BASE_URL": "",
                "OPENAI_BASE_URL": "",
                "LLM_MODEL": "",
                "OPENAI_MODEL": "",
            },
            clear=False,
        ):
            st = worker.get_cloud_api_status()
            self.assertTrue(st["configured"])
            self.assertEqual(st["provider"], "gemini")
            self.assertEqual(st["model"], "gemini-3.5-flash-lite")
            self.assertNotIn("AIza-fake-gemini-key", json.dumps(st))

        # Verify Groq headers + HTTP 400 response_format fallback
        captured = []

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "choices": [{"message": {"content": '{"top":"ok"}'}, "finish_reason": "stop"}],
                        "usage": {"total_tokens": 12},
                    }
                ).encode("utf-8")

        class _FakeOpener:
            def open(self, req, timeout=180):
                body = json.loads(req.data.decode("utf-8"))
                captured.append((req.full_url, dict(req.headers), body))
                if len(captured) == 1:
                    raise HTTPError(
                        req.full_url,
                        400,
                        "Bad Request",
                        {},
                        io.BytesIO(b"response_format not supported"),
                    )
                return _FakeResp()

        with patch.object(worker, "build_opener", return_value=_FakeOpener()):
            gen = worker._make_openai_generator(api_key="gsk-test-123", api_provider="groq")
            out, usage = gen("hello", "sys", json_output=True)
            self.assertEqual(out, '{"top":"ok"}')
            self.assertEqual(usage.get("total_tokens"), 12)
            self.assertEqual(len(captured), 2)
            url0, hdr0, body0 = captured[0]
            _, _, body1 = captured[1]
            self.assertEqual(url0, "https://api.groq.com/openai/v1/chat/completions")
            hdr_lower = {k.lower(): v for k, v in hdr0.items()}
            self.assertEqual(hdr_lower.get("authorization"), "Bearer gsk-test-123")
            self.assertEqual(hdr_lower.get("user-agent"), "Spec2RTL-Web/1.0")
            self.assertIn("response_format", body0)
            self.assertNotIn("response_format", body1)

    def test_remote_vllm_url_normalization_and_bearer_token(self):
        self.assertEqual(
            worker._normalize_openai_endpoint("https://api.groq.com/openai/v1", "/v1/chat/completions"),
            "https://api.groq.com/openai/v1/chat/completions",
        )
        self.assertEqual(
            worker._normalize_openai_endpoint(
                "https://generativelanguage.googleapis.com/v1beta/openai",
                "/v1/chat/completions",
            ),
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        self.assertEqual(
            worker._normalize_openai_endpoint("http://127.0.0.1:18080", "/v1/chat/completions"),
            "http://127.0.0.1:18080/v1/chat/completions",
        )
        self.assertEqual(
            worker._normalize_openai_endpoint("http://127.0.0.1:18080/v1", "/v1/models"),
            "http://127.0.0.1:18080/v1/models",
        )

        seen_reqs = []

        class _FakeRemoteResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "data": [{"id": "custom-14b"}],
                        "choices": [{"message": {"content": "module x; endmodule"}, "finish_reason": "stop"}],
                        "usage": {},
                    }
                ).encode("utf-8")

        class _FakeRemoteOpener:
            def open(self, req, timeout=180):
                seen_reqs.append((req.full_url, {k.lower(): v for k, v in req.headers.items()}))
                return _FakeRemoteResp()

        remote_env = {
            "TKLLS_REMOTE_URL": "https://demo.endpoints.huggingface.cloud/v1",
            "TKLLS_REMOTE_API_KEY": "hf_secret_token_999",
        }
        with patch.dict(os.environ, remote_env, clear=False):
            with patch.object(worker, "build_opener", return_value=_FakeRemoteOpener()):
                gen = worker._make_remote_generator("https://demo.endpoints.huggingface.cloud/v1")
                txt, _ = gen("make module", "sys", json_output=False)
                self.assertIn("module x", txt)
                self.assertEqual(seen_reqs[0][0], "https://demo.endpoints.huggingface.cloud/v1/models")
                self.assertEqual(seen_reqs[0][1].get("authorization"), "Bearer hf_secret_token_999")
                self.assertEqual(
                    seen_reqs[1][0],
                    "https://demo.endpoints.huggingface.cloud/v1/chat/completions",
                )
                self.assertEqual(seen_reqs[1][1].get("authorization"), "Bearer hf_secret_token_999")
                self.assertEqual(seen_reqs[1][1].get("user-agent"), "Spec2RTL-Web/1.0")

                seen_reqs.clear()
                worker.probe_remote_vllm("https://attacker.example")
                self.assertNotIn("authorization", seen_reqs[0][1])

    def test_health_does_not_wake_serverless_gpu(self):
        try:
            from fastapi.testclient import TestClient
            import app as web_app
        except ImportError as exc:
            self.skipTest(f"fastapi/httpx not installed: {exc}")
        with patch.dict(os.environ, {"TKLLS_REMOTE_URL": "https://demo--x.modal.run"}, clear=False):
            with patch.object(web_app, "probe_remote_vllm") as probe:
                with TestClient(web_app.app) as client:
                    status = client.get("/api/health").json()["remote_vllm"]
        probe.assert_not_called()
        self.assertTrue(status["serverless"])

    def test_saas_guards_and_secret_scrubbing(self):
        try:
            from fastapi.testclient import TestClient
            import app as web_app
        except ImportError as exc:
            self.skipTest(f"FastAPI/TestClient unavailable: {exc}")

        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = str(Path(tmp) / "jobs")
            runs_dir = str(Path(tmp) / "runs")
            with patch.dict(
                os.environ,
                {
                    "CAMUNDA_JOBS_DIR": jobs_dir,
                    "CAMUNDA_RUNS_DIR": runs_dir,
                    "CAMUNDA_ENGINE_MODE": "embedded",
                    "GEMINI_API_KEY": "AIza-do-not-leak-me",
                    "GROQ_API_KEY": "",
                },
                clear=False,
            ):
                job_store.create_job(
                    "sec1",
                    "counter",
                    api_key="sk-secret-1",
                    remote_api_key="hf-secret-2",
                )
                job_store.update_job("sec1", api_key="sk-secret-3", remote_api_key="hf-secret-4")
                raw = (Path(jobs_dir) / "sec1.json").read_text(encoding="utf-8")
                for secret in ("sk-secret-1", "hf-secret-2", "sk-secret-3", "hf-secret-4"):
                    self.assertNotIn(secret, raw)

                with TestClient(web_app.app) as client:
                    r_h = client.get("/api/health")
                    self.assertEqual(r_h.status_code, 200)
                    body_txt = r_h.text
                    self.assertNotIn("AIza-do-not-leak-me", body_txt)
                    h = r_h.json()
                    self.assertTrue(h["cloud_api"]["configured"])
                    self.assertEqual(h["cloud_api"]["provider"], "gemini")

                    r_big = client.post(
                        "/api/generate",
                        json={"prompt": "a" * 15001, "engine_mode": "embedded"},
                    )
                    self.assertEqual(r_big.status_code, 400)

    def test_hf_space_dockerfile_and_dockerignore(self):
        df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        for token in ("iverilog", "yosys", "netlistsvg", "7860", "1000", "CAMUNDA_ENGINE_MODE=embedded"):
            self.assertIn(token, df)
        self.assertNotIn("\r", df)

        di = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        for token in ("*.gguf", "BACKUP_*.tar.gz", "model_runs", "camunda_web/jobs"):
            self.assertIn(token, di)

        reqs = (ROOT / "camunda_web" / "requirements_saas.txt").read_text(encoding="utf-8")
        self.assertIn("fastapi", reqs)
        self.assertNotIn("pyzeebe", reqs)

    def test_diagram_gen_gate_level_and_large_circuit_rtl_fallback(self):
        import diagram_gen
        import subprocess

        def _write_fake_netlist(script: str, cell_count: int):
            marker = 'write_json "'
            idx = script.find(marker)
            if idx != -1:
                out_path = script[idx + len(marker) :].split('"', 1)[0]
                cells = {f"c{i}": {"type": "$_AND_"} for i in range(cell_count)}
                Path(out_path).write_text(
                    json.dumps({"modules": {"top": {"cells": cells}}}),
                    encoding="utf-8",
                )

        with tempfile.TemporaryDirectory() as tmp:
            v_file = Path(tmp) / "m.v"
            v_file.write_text("module m(input a, input b, output y); assign y = a & b; endmodule\n", encoding="utf-8")

            # Case 1: 12-cell circuit uses gate-level ABC output directly
            calls_small = []

            def fake_run_small(cmd, capture_output=True, text=True, timeout=30, shell=False):
                calls_small.append(cmd)
                if cmd[0] == "yosys":
                    _write_fake_netlist(cmd[3], 12)
                elif cmd[0] == "netlistsvg":
                    Path(cmd[3]).write_text("<svg>gate</svg>", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(diagram_gen, "setup_eda_path", return_value={"yosys": "yosys", "netlistsvg": "netlistsvg"}):
                with patch.object(diagram_gen.subprocess, "run", side_effect=fake_run_small):
                    svg, err = diagram_gen.generate_logic_svg(str(v_file), top_module="m")
            self.assertEqual(err, "")
            self.assertEqual(svg, "<svg>gate</svg>")
            self.assertEqual(len(calls_small), 2)
            self.assertIn("abc -g AND,OR,XOR,NAND,NOR,XNOR", calls_small[0][3])
            self.assertTrue(calls_small[1][1].endswith("gate.json"))

            # Case 2: 250-cell circuit (>200) automatically falls back to RTL schematic
            calls_large = []

            def fake_run_large(cmd, capture_output=True, text=True, timeout=30, shell=False):
                calls_large.append(cmd)
                if cmd[0] == "yosys":
                    _write_fake_netlist(cmd[3], 250 if "gate.json" in cmd[3] else 10)
                elif cmd[0] == "netlistsvg":
                    Path(cmd[3]).write_text("<svg>rtl</svg>", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(diagram_gen, "setup_eda_path", return_value={"yosys": "yosys", "netlistsvg": "netlistsvg"}):
                with patch.object(diagram_gen.subprocess, "run", side_effect=fake_run_large):
                    svg2, err2 = diagram_gen.generate_logic_svg(str(v_file), top_module="m")
            self.assertEqual(err2, "")
            self.assertEqual(svg2, "<svg>rtl</svg>")
            self.assertEqual(len(calls_large), 3)
            self.assertIn("gate.json", calls_large[0][3])
            self.assertIn("rtl.json", calls_large[1][3])
            self.assertNotIn("abc -g", calls_large[1][3])
            self.assertTrue(calls_large[2][1].endswith("rtl.json"))

    def test_mermaid_fsm_nested_case_and_custom_state_var(self):
        import diagram_gen

        rtl = """module vending_machine(
    input wire clk,
    input wire rst,
    input wire [1:0] coin,
    output reg dispense,
    output reg change
);
    localparam [1:0] S0 = 2'd0, S5 = 2'd1, S10 = 2'd2;
    reg [1:0] current_state, next_state;

    always @(*) begin
        next_state = current_state;
        dispense = 1'b0;
        change = 1'b0;
        case (current_state)
            S0: begin
                case (coin)
                    2'b01: next_state = S5;
                    2'b10: next_state = S10;
                    default: next_state = S0;
                endcase
            end
            S5: begin
                case (coin)
                    2'b01: next_state = S10;
                    2'b10: begin
                        dispense = 1'b1;
                        next_state = S0;
                    end
                    default: next_state = S5;
                endcase
            end
            S10: begin
                case (coin)
                    2'b01: begin
                        dispense = 1'b1;
                        next_state = S0;
                    end
                    2'b10: begin
                        dispense = 1'b1;
                        change = 1'b1;
                        next_state = S0;
                    end
                    default: next_state = S10;
                endcase
            end
            default: next_state = S0;
        endcase
    end
endmodule
"""
        mmd = diagram_gen.generate_mermaid_fsm(rtl)
        self.assertIn("stateDiagram-v2", mmd)
        self.assertIn("S0 --> S5", mmd)
        self.assertIn("S0 --> S10", mmd)
        self.assertIn("S5 --> S10", mmd)
        self.assertIn("S5 --> S0", mmd)
        self.assertIn("S10 --> S0", mmd)
        self.assertNotIn("2'b01", mmd)
        self.assertNotIn("2'b10", mmd)

    def test_mermaid_fsm_golden_vending_and_ternary_lock(self):
        import json
        from pathlib import Path
        import diagram_gen

        hdb = json.loads(
            (Path(__file__).resolve().parent.parent / "knowledge_base" / "hardware_db.json").read_text(
                encoding="utf-8"
            )
        )
        vending_entry = next(x for x in hdb if x.get("id") == "vdb_core_vending_15k")
        mmd_vend = diagram_gen.generate_mermaid_fsm(vending_entry["golden_rtl"])
        self.assertIn("stateDiagram-v2", mmd_vend)
        for edge in ("S0 --> S5", "S0 --> S10", "S5 --> S10", "S5 --> S0", "S10 --> S0"):
            self.assertIn(edge, mmd_vend)

        lock_entry = next(x for x in hdb if x.get("id") == "vdb_core_digital_lock_4digit")
        mmd_lock = diagram_gen.generate_mermaid_fsm(lock_entry["golden_rtl"])
        self.assertIn("stateDiagram-v2", mmd_lock)
        for edge in ("S0 --> S1", "S1 --> S2", "S2 --> S3", "S3 --> S_UNLOCK", "S3 --> S0"):
            self.assertIn(edge, mmd_lock)

    def test_diagram_gen_timeout_falls_back_to_rtl_json(self):
        import json
        from pathlib import Path
        import subprocess
        import tempfile
        from unittest.mock import patch
        import diagram_gen

        with tempfile.TemporaryDirectory() as td:
            v_file = Path(td) / "big.v"
            v_file.write_text("module big(input a, output y); assign y = a; endmodule\n", encoding="utf-8")
            calls = []

            def fake_run(cmd, **kw):
                calls.append(list(cmd))
                if cmd[0] == "yosys":
                    script = cmd[3]
                    out_path = script.split('write_json "')[-1].split('"')[0]
                    if "gate.json" in out_path:
                        Path(out_path).write_text(json.dumps({"modules": {"big": {"cells": {"c1": {}}}}}), encoding="utf-8")
                    else:
                        Path(out_path).write_text(json.dumps({"modules": {"big": {"cells": {}}}}), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "netlistsvg":
                    if "gate.json" in cmd[1]:
                        raise subprocess.TimeoutExpired(cmd, timeout=25)
                    Path(cmd[3]).write_text("<svg>rtl-fallback</svg>", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                raise AssertionError(cmd)

            with patch.object(diagram_gen, "setup_eda_path", return_value={"yosys": "yosys", "netlistsvg": "netlistsvg"}):
                with patch.object(diagram_gen.subprocess, "run", side_effect=fake_run):
                    svg, err = diagram_gen.generate_logic_svg(str(v_file), top_module="big")
            self.assertEqual(err, "")
            self.assertEqual(svg, "<svg>rtl-fallback</svg>")
            self.assertTrue(any("rtl.json" in c[1] for c in calls if c[0] == "netlistsvg"))

    def test_diagram_gen_rtl_timeout_returns_graceful_error(self):
        import json
        from pathlib import Path
        import subprocess
        import tempfile
        from unittest.mock import patch
        import diagram_gen

        with tempfile.TemporaryDirectory() as td:
            v_file = Path(td) / "huge.v"
            v_file.write_text("module huge(input a, output y); assign y = a; endmodule\n", encoding="utf-8")

            def fake_run(cmd, **kw):
                if cmd[0] == "yosys":
                    script = cmd[3]
                    out_path = script.split('write_json "')[-1].split('"')[0]
                    Path(out_path).write_text(json.dumps({"modules": {"huge": {"cells": {}}}}), encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                raise subprocess.TimeoutExpired(cmd, timeout=25)

            with patch.object(diagram_gen, "setup_eda_path", return_value={"yosys": "yosys", "netlistsvg": "netlistsvg"}):
                with patch.object(diagram_gen.subprocess, "run", side_effect=fake_run):
                    svg, err = diagram_gen.generate_logic_svg(str(v_file), top_module="huge")
            self.assertEqual(svg, "")
            self.assertIn("timed out", err.lower())

    def test_cloud_api_retries_transient_503_and_succeeds(self):
        import io
        import json
        import os
        from unittest.mock import patch
        from urllib.error import HTTPError
        import worker

        class FakeResp:
            def __init__(self, body):
                self._b = body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return self._b

        attempts = {"n": 0}

        class FakeOpener:
            def open(self, req, timeout=180):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise HTTPError(req.full_url, 503, "UNAVAILABLE", None, io.BytesIO(b"busy"))
                payload = {"choices": [{"message": {"content": "module ok; endmodule"}, "finish_reason": "stop"}], "usage": {}}
                return FakeResp(json.dumps(payload).encode("utf-8"))

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GROQ_API_KEY": ""}, clear=False):
            with patch.object(worker, "_CLOUD_RETRY_DELAYS", (0.0,)):
                with patch.object(worker, "build_opener", return_value=FakeOpener()):
                    gen = worker._make_openai_generator(api_provider="gemini")
                    txt, _ = gen("hello")
        self.assertEqual(txt, "module ok; endmodule")
        self.assertEqual(attempts["n"], 2)

    def test_cloud_api_failover_from_gemini_to_groq_on_503(self):
        import io
        import json
        import os
        from unittest.mock import patch
        from urllib.error import HTTPError
        import worker

        class FakeResp:
            def __init__(self, body):
                self._b = body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return self._b

        seen_hosts = []

        class FakeOpener:
            def open(self, req, timeout=180):
                seen_hosts.append(req.full_url)
                if "googleapis" in req.full_url:
                    raise HTTPError(req.full_url, 503, "UNAVAILABLE", None, io.BytesIO(b"overloaded"))
                payload = {"choices": [{"message": {"content": "from groq"}, "finish_reason": "stop"}], "usage": {}}
                return FakeResp(json.dumps(payload).encode("utf-8"))

        with patch.dict(os.environ, {"GEMINI_API_KEY": "g-key", "GROQ_API_KEY": "q-key"}, clear=False):
            with patch.object(worker, "_CLOUD_RETRY_DELAYS", (0.0,)):
                with patch.object(worker, "build_opener", return_value=FakeOpener()):
                    gen = worker._make_openai_generator(api_provider="gemini")
                    txt, _ = gen("hello")
        self.assertEqual(txt, "from groq")
        self.assertTrue(any("api.groq.com" in u for u in seen_hosts))

    def test_index_html_has_12_matching_presets(self):
        from pathlib import Path
        import re

        html = (Path(__file__).resolve().parent.parent / "camunda_web" / "static" / "index.html").read_text(encoding="utf-8")
        btn_keys = re.findall(r"onclick=\"setPreset\('([a-z0-9_]+)',\s*this\)\"", html)
        self.assertEqual(len(btn_keys), 12, btn_keys)
        m_obj = re.search(r"const PRESETS = \{(.*?)\};", html, re.S)
        self.assertIsNotNone(m_obj)
        obj_keys = re.findall(r"^\s*([a-z0-9_]+)\s*:", m_obj.group(1), re.M)
        self.assertEqual(set(btn_keys), set(obj_keys))

    def test_rag_kb_new_golden_modules_present_and_verified(self):
        import json
        from pathlib import Path

        hdb = json.loads(
            (Path(__file__).resolve().parent.parent / "knowledge_base" / "hardware_db.json").read_text(encoding="utf-8")
        )
        ids = {x.get("id") for x in hdb}
        for req_id in (
            "vdb_core_pulse_detector",
            "vdb_core_sipo_4bit",
            "vdb_core_universal_shift_reg4",
            "vdb_core_shift_add_mul4",
            "vdb_core_uart_rx_8n1",
            "vdb_core_single_port_ram_16x8",
        ):
            self.assertIn(req_id, ids)

    def test_resolve_backend_auto_trusts_modal_serverless_url_without_fast_probe(self):
        import os
        from unittest.mock import patch
        import worker

        modal_url = "https://demo--verilogdb-vllm-14b-serve.modal.run"
        with patch.dict(os.environ, {"TKLLS_REMOTE_URL": modal_url}, clear=False):
            with patch.object(worker, "probe_remote_vllm", return_value={"ok": False, "models": []}):
                with patch.object(worker, "parallel_width", return_value=1):
                    label, _gen = worker.resolve_backend("auto")
        self.assertTrue(label.startswith("remote_vllm ("), label)
        self.assertIn(modal_url, label)

    def test_remote_vllm_retries_transient_503_cold_start(self):
        import io
        import json
        from unittest.mock import patch
        from urllib.error import HTTPError
        import worker

        class FakeResp:
            def __init__(self, body):
                self._b = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self._b

        attempts = {"n": 0}
        models_seen = []

        class FakeOpener:
            def open(self, req, timeout=420):
                attempts["n"] += 1
                body = json.loads(req.data.decode("utf-8"))
                models_seen.append(body.get("model"))
                if attempts["n"] == 1:
                    raise HTTPError(req.full_url, 503, "UNAVAILABLE", None, io.BytesIO(b"waking up"))
                payload = {
                    "choices": [{"message": {"content": "module modal_ok; endmodule"}, "finish_reason": "stop"}],
                    "usage": {},
                }
                return FakeResp(json.dumps(payload).encode("utf-8"))

        with patch.object(worker, "_REMOTE_RETRY_DELAYS", (0.0,)):
            with patch.object(worker, "probe_remote_vllm", return_value={"ok": False, "models": []}):
                with patch.object(worker, "parallel_width", return_value=1):
                    with patch.object(worker, "build_opener", return_value=FakeOpener()):
                        gen = worker._make_remote_generator("https://demo--verilogdb-vllm-14b-serve.modal.run")
                        txt, _ = gen("hello")
        self.assertEqual(txt, "module modal_ok; endmodule")
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(models_seen, ["rtl", "rtl"])

    def test_deploy_modal_vllm_adapter_resolver_and_syntax(self):
        import ast
        import importlib.util
        from pathlib import Path
        import tempfile

        script_path = Path(__file__).resolve().parent.parent / "lab_training" / "deploy_modal_vllm.py"
        src = script_path.read_text(encoding="utf-8")
        ast.parse(src, filename=str(script_path), feature_version=(3, 10))
        self.assertNotIn("if _LOCAL_API_KEY", src)
        self.assertIn("modal.Secret.from_dict", src)

        spec = importlib.util.spec_from_file_location("deploy_modal_vllm", str(script_path))
        self.assertIsNotNone(spec)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flat = root / "kb4_orpo"
            flat.mkdir(parents=True)
            (flat / "adapter_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(mod.resolve_adapter_dir(root, "kb4_orpo"), str(flat))

            nested = root / "kb3_lora_repair" / "adapter"
            nested.mkdir(parents=True)
            (nested / "adapter_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(mod.resolve_adapter_dir(root, "kb3_lora_repair"), str(nested))

            self.assertIsNone(mod.resolve_adapter_dir(root, "missing_adapter"))


if __name__ == "__main__":
    unittest.main()
