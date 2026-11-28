"""Interactive natural-language to verified Quartus project."""
import argparse
from contextlib import nullcontext
from datetime import datetime
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from design_contract import (
    PLAN,
    reconcile_combinational_oracle,
    reconcile_sequential_oracle,
    record_sync_reset,
    render_testbench,
    validate_contract,
)
from flywheel import record_verified_run
from local_api import checkpoint_path, serve
from model_flow import ROOT, INSTRUCTION, OutputLimitError, api_generate, configure_console, evaluate, make_prompt, retrieve, write_json
from spec_analyzer import remove_vietnamese_accents


def plan_design(prompt, generate, run, report, external_bench=False):
    correction = ""
    instructions = PLAN
    if external_bench:
        instructions = """Extract the Verilog interface from the latest hardware request. An independent testbench already exists.
Return a JSON object with top, behavior, inputs and outputs (maps of port names to unsigned bit widths),
clock (null or an object with name, edge equal to posedge or negedge, mhz), synchronous_reset (port name or null), and cases: [].
Use null for unspecified frequency. Choose sensible port names when not specified. Never generate any test vectors.
If the required behavior is ambiguous ask a short question in Vietnamese in {"questions":[...]}."""
    attempt = 0
    failures = 0
    answered = set()
    while failures < 4:
        attempt += 1
        plan_temp = 0.0 if failures == 0 else min(0.55, 0.22 * failures)
        try:
            try:
                reply, usage = generate(prompt + correction, instructions, True, temperature=plan_temp)
            except TypeError:
                reply, usage = generate(prompt + correction, instructions, True)
        except OutputLimitError as err:
            failures += 1
            (run / f"plan-{attempt}.txt").write_text(str(err), encoding="utf-8")
            correction = "\nKeep the complete JSON short: use only five representative cycles. Skip long boundary sequences."
            continue
        report["planning_usage"].append(usage)
        (run / f"plan-{attempt}.txt").write_text(reply, encoding="utf-8")
        try:
            plan = json.loads(reply)
            if isinstance(plan, dict) and plan.get("questions"):
                questions = plan["questions"]
                if not isinstance(questions, list) or not all(isinstance(q, str) for q in questions):
                    raise ValueError("questions phải là một danh sách câu hỏi.")
                questions = [q for q in questions if not re.search(
                    r"(?:ten (?:cua )?(?:port|cong|chan)|(?:port|cong|chan).*?(?:ten (?:la )?gi|dat ten)|port name|"
                    r"(?:can co|co them|them)\s+(?:ngo|cong|chan|port|tin hieu).*?\bkhac\b)",
                    remove_vietnamese_accents(q))]
                normalized = remove_vietnamese_accents(prompt)
                if not questions and "dem so bit 1" in normalized and not re.search(
                    r"noi tiep|song song|tung bit|mot bit|moi canh|cung luc|\d+\s*bit", normalized
                ):
                    questions = ["Bạn muốn đếm trong một từ dữ liệu song song hay đếm từng bit theo clock?"]
                if not questions:
                    failures += 1
                    correction = "\nChoose the port names yourself. Ask only about missing behavior or return the design."
                    continue
                questions = [q for q in questions if q.casefold().strip(" ?.") not in answered]
                if not questions:
                    failures += 1
                    correction = (
                        "\nDo NOT repeat already-answered questions: "
                        + json.dumps(sorted(answered), ensure_ascii=False)
                        + ". Ask ONE new concrete question about missing inputs/thresholds/outputs, or return the complete design JSON."
                    )
                    continue
                write_json(run / "questions.json", questions)
                print("\n".join(questions), flush=True)
                if not sys.stdin.isatty():
                    report["status"] = "needs_clarification"
                    return None, prompt
                try:
                    answer = input("Bổ sung yêu cầu: ").strip()
                except EOFError:
                    answer = ""
                if not answer:
                    report["status"] = "needs_clarification"
                    return None, prompt
                answered.update(q.casefold().strip(" ?.") for q in questions)
                prompt += "\nClarification: " + " ".join(questions) + "\nLatest user requirement: " + answer
                (run / "request.txt").write_text(prompt, encoding="utf-8")
                correction = ""
                failures = 0
                continue
            # Normalize port width maps if the planner nested metadata objects like {"clk": {"name":"clk","mhz":50}}
            if isinstance(plan, dict):
                for pgroup in ("inputs", "outputs"):
                    pmap = plan.get(pgroup)
                    if isinstance(pmap, dict):
                        for pname, pval in list(pmap.items()):
                            if isinstance(pval, dict):
                                if pgroup == "inputs" and not plan.get("clock") and pval.get("edge") and re.search(r"clk|clock", pname, re.I):
                                    plan["clock"] = {
                                        "name": pname,
                                        "edge": pval.get("edge", "posedge"),
                                        "mhz": pval.get("mhz"),
                                    }
                                w_guess = pval.get("width", 1)
                                pmap[pname] = w_guess if isinstance(w_guess, int) and w_guess >= 1 else 1
                            elif isinstance(pval, str) and pval.strip().isdigit():
                                pmap[pname] = int(pval.strip())
            # A newly powered sequential DUT has no known state until its first edge.
            # Drop only the planner's guessed pre-edge observation, preserving every post-edge check.
            if isinstance(plan, dict) and plan.get("clock") and isinstance(plan.get("cases"), list) and plan["cases"]:
                first = plan["cases"][0]
                if isinstance(first, dict) and first.pop("before", None) is not None:
                    report["plan_note"] = "Bỏ kỳ vọng trước cạnh clock đầu tiên vì trạng thái ban đầu chưa xác định."
            clock = plan.get("clock") if isinstance(plan, dict) else None
            if clock is None and isinstance(plan, dict):
                if "synchronous_reset" in plan:
                    plan["synchronous_reset"] = None
                if "asynchronous_reset" in plan:
                    plan["asynchronous_reset"] = None
                if isinstance(plan.get("behavior"), str):
                    cleaned_beh = re.sub(
                        r"[^.;]*(?:\breset\b|\bchu\s*k[yỳ]\b|\bcạnh\s*lên\b|\bcạnh\s*xuống\b)[^.;]*[.;]?\s*",
                        "",
                        plan["behavior"],
                        flags=re.I,
                    ).strip()
                    if cleaned_beh:
                        plan["behavior"] = cleaned_beh
                if reconcile_combinational_oracle(plan, prompt):
                    report["oracle_reconciled"] = True
            if isinstance(clock, dict) and isinstance(clock.get("edge"), str):
                edge = clock["edge"].strip().lower()
                clock["edge"] = {"rising": "posedge", "falling": "negedge",
                                 "rising edge": "posedge", "falling edge": "negedge"}.get(edge, edge)
            if isinstance(clock, dict) and isinstance(clock.get("name"), str) and isinstance(plan.get("cases"), list):
                clk_port = clock["name"]
                for item in plan["cases"]:
                    if isinstance(item, dict) and isinstance(item.get("in"), dict) and clk_port in item["in"] and clk_port not in plan.get("outputs", {}):
                        item["in"].pop(clk_port, None)
                record_sync_reset(plan, prompt)
                # Prune phantom unused inputs invented by the planner from template examples (never named in prompt & constant across all cases)
                rst_ports = {plan.get("synchronous_reset")}
                if isinstance(plan.get("asynchronous_reset"), dict):
                    rst_ports.add(plan["asynchronous_reset"].get("name"))
                for in_p in list((plan.get("inputs") or {}).keys()):
                    if in_p == clk_port or in_p in rst_ports or len(plan["inputs"]) <= 1:
                        continue
                    if not re.search(r"\b" + re.escape(in_p) + r"\b", prompt, re.I):
                        vals_seen = {
                            cs["in"].get(in_p)
                            for cs in plan["cases"]
                            if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and in_p in cs["in"]
                        }
                        if len(vals_seen) <= 1:
                            plan["inputs"].pop(in_p, None)
                            for cs in plan["cases"]:
                                if isinstance(cs, dict) and isinstance(cs.get("in"), dict):
                                    cs["in"].pop(in_p, None)
                if reconcile_sequential_oracle(plan, prompt):
                    report["oracle_reconciled"] = True
                elif not plan.get("asynchronous_reset") and len(plan["cases"]) > 2:
                    cleaned_cases = [plan["cases"][0]]
                    for idx in range(1, len(plan["cases"])):
                        cur = plan["cases"][idx]
                        prev_out = cleaned_cases[-1].get("out") if isinstance(cleaned_cases[-1], dict) else None
                        cur_bef = cur.get("before") if isinstance(cur, dict) else None
                        if isinstance(prev_out, dict) and isinstance(cur_bef, dict) and any(
                            cur_bef.get(k) != prev_out.get(k) for k in cur_bef if k in prev_out
                        ):
                            # Skip detached transition rule inserted out-of-order when remaining cases still >= 2
                            if len(cleaned_cases) + (len(plan["cases"]) - idx - 1) >= 2:
                                continue
                        cleaned_cases.append(cur)
                    plan["cases"] = cleaned_cases
            validate_contract(plan, external_bench=external_bench)
            record_sync_reset(plan, prompt)
            return plan, prompt
        except ValueError as err:
            failures += 1
            brief_prev = reply[:600]
            if isinstance(locals().get("plan"), dict):
                header_preview = {k: plan.get(k) for k in ("top", "inputs", "outputs", "clock", "synchronous_reset")}
                brief_prev = json.dumps(header_preview, ensure_ascii=False)
            correction = (
                f"\nFix the JSON plan (do NOT ask questions; return the complete corrected design JSON with integer port widths). "
                f"Validator error: {err}\nPrevious header: {brief_prev}"
            )
    raise ValueError("Mô hình trả về bốn phản hồi không dùng được. Các câu trả lời đã được lưu tại "
                     + str(run / "request.txt"))


def main(argv=None):
    configure_console()
    p = argparse.ArgumentParser(description="Nhập yêu cầu bằng tiếng Việt để tạo project Quartus.")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--prompt")
    source.add_argument("--spec", type=Path)
    p.add_argument("--mode", choices=["auto", "api", "api-rag", "qwen-rag"], default="auto")
    p.add_argument("--model", default=os.getenv("OPENAI_MODEL", "gpt-4o-mini"))
    p.add_argument("--ask-key", action="store_true", help="Nhập khóa OpenAI có che ký tự cho lần chạy này")
    p.add_argument("--qwen", type=Path, default=checkpoint_path())
    p.add_argument("--adapter", type=Path, help="Adapter LoRA GGUF dùng khi Qwen sinh hoặc sửa RTL")
    p.add_argument("--gpu-layers", type=int, default=18)
    p.add_argument("--contract", type=Path, help="Dùng lại contract.json đã duyệt")
    p.add_argument("--plan-only", action="store_true", help="Chỉ lập đặc tả và testbench để xem trước")
    p.add_argument("--tb", type=Path, help="Thay bảng test bằng testbench độc lập đã kiểm tra")
    p.add_argument("--rtl", type=Path, help="Kiểm thử RTL hiện có rồi yêu cầu mô hình sửa khi sai")
    p.add_argument("--tb-top", help="Tên module trong testbench riêng")
    p.add_argument("--sdc", type=Path)
    p.add_argument("--repairs", type=int, choices=range(4), default=2)
    p.add_argument("--project-only", action="store_true", help="Xuất project sau mô phỏng, bỏ qua full compile")
    p.add_argument("--out", type=Path, default=ROOT / "model_runs")
    args = p.parse_args(argv)
    if args.tb_top and (not args.tb or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", args.tb_top)):
        p.error("--tb-top cần --tb và tên module hợp lệ.")
    for path in [args.spec, args.contract, args.tb, args.rtl, args.sdc]:
        if path and not path.is_file():
            p.error(f"Không tìm thấy tệp {path}")
    if args.gpu_layers < -1:
        p.error("--gpu-layers phải >= -1")
    if args.prompt is not None:
        prompt = args.prompt
    elif args.spec:
        prompt = args.spec.read_text(encoding="utf-8-sig")
    elif args.contract:
        prompt = "Implement the reviewed hardware contract."
    else:
        try:
            prompt = input("Bạn muốn tạo mạch gì? ")
        except EOFError:
            p.error("Cần nhập --prompt hoặc --spec.")
    prompt = re.sub(r"^(?:\s*(?:Bạn muốn tạo mạch gì\??|Bổ sung yêu cầu:?)\s*)+", "", prompt, flags=re.I).strip()
    if not prompt:
        p.error("Yêu cầu trống.")
    if args.ask_key:
        os.environ["OPENAI_API_KEY"] = getpass.getpass("OpenAI API key: ").strip()
    mode = args.mode
    adapter = args.adapter or os.getenv("TKLLS_RTL_LORA")
    if mode == "auto":
        mode = "api-rag" if os.getenv("OPENAI_API_KEY") and not adapter else "qwen-rag"
    if args.adapter and mode != "qwen-rag":
        p.error("--adapter dùng với --mode qwen-rag.")
    args.out.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(dir=str(args.out.resolve()), prefix=datetime.now().strftime("design-%Y%m%d-%H%M%S-")))
    (run / "request.txt").write_text(prompt.strip(), encoding="utf-8")
    report = {"mode": mode, "model": str(args.qwen) if mode == "qwen-rag" else args.model,
              "planning_usage": [], "attempts": [], "quartus": "not_run", "status": "planning"}
    if mode == "qwen-rag" and adapter:
        report["adapter"] = str(Path(adapter).resolve())
    args.compile = not args.project_only
    started = time.monotonic()
    print("Thư mục kết quả:", run, flush=True)
    try:
        if args.contract and args.plan_only:
            service = nullcontext(None)
        elif mode == "qwen-rag":
            service = serve(args.qwen, args.gpu_layers, run, args.adapter)
        else:
            service = nullcontext(lambda q, ins, obj=False: api_generate(q, args.model, ins, obj))
        with service as generate:
            if args.contract:
                contract = validate_contract(json.loads(args.contract.read_text(encoding="utf-8-sig")), external_bench=bool(args.tb))
                if "synchronous_reset" not in contract:
                    record_sync_reset(contract, prompt + "\n" + contract["behavior"])
            else:
                print("Đang chuyển yêu cầu thành đặc tả và ca kiểm thử...", flush=True)
                contract, prompt = plan_design(prompt, generate, run, report, external_bench=bool(args.tb))
                if contract is None:
                    return 2
            top = contract["top"]
            report["top"] = top
            write_json(run / "contract.json", contract)
            tb = run / "testbench.v"
            if args.tb:
                shutil.copyfile(args.tb, tb)
                report["testbench"] = "supplied"
            else:
                tb.write_text(render_testbench(contract), encoding="ascii")
                report["testbench"] = "contract_vectors"
            print(f"{top}: {contract['behavior']}", flush=True)
            if args.plan_only:
                report["status"] = "plan_ready"
                return 0
            clk = contract.get("clock")
            args.user_constrained = bool(args.sdc or (clk and clk.get("mhz")))
            if not args.sdc and clk:
                ref_mhz = clk.get("mhz") or 50.0
                args.sdc = run / "constraints.sdc"
                args.sdc.write_text("create_clock -period %.6f [get_ports {%s}]\n" %
                                    (1000 / ref_mhz, clk["name"]), encoding="ascii")
            interface = {k: contract[k] for k in ("top", "inputs", "outputs", "behavior")}
            interface["clock"] = clk
            spec = prompt + "\nAgreed interface and behavior:\n" + json.dumps(interface, ensure_ascii=False)
            reset = contract.get("synchronous_reset")
            async_rst = contract.get("asynchronous_reset")
            if not clk:
                spec += (
                    f"\nPurely combinational module (NO clock, NO reset): declare ONLY inputs "
                    f"{list(contract['inputs'])} and outputs {list(contract['outputs'])}."
                )
            elif reset:
                spec += (f"\nSynchronous reset {reset}: use always @({clk['edge']} {clk['name']}) "
                         f"for sequential state. Sample {reset} inside that block. Preserve the specified cycle latency.")
            elif isinstance(async_rst, dict) and async_rst.get("name"):
                spec += (f"\nAsynchronous reset {async_rst['name']}: use always @({clk['edge']} {clk['name']} "
                         f"or {async_rst['edge']} {async_rst['name']}) and clear state immediately when active.")
            # Strip intermediate clarification questions before RAG so rejected options (e.g. 'serial') never pollute retrieval
            rag_text = re.sub(r"\nClarification:.*?(?=\nLatest user requirement:|\Z)", "", prompt, flags=re.S)
            rag_text = f"{rag_text}\n{contract['behavior']}"
            examples = retrieve(
                rag_text,
                top,
                2,
                synchronous_reset=bool(reset),
                asynchronous_reset=bool(async_rst),
                sequential=bool(clk),
            ) if mode.endswith("-rag") else []
            report["example_ids"] = [x["id"] for x in examples]
            query = make_prompt(spec, top, examples)
            (run / "prompt.txt").write_text(query, encoding="utf-8")
            print("Đang sinh RTL, mô phỏng và kiểm tra Quartus...", flush=True)
            seed = args.rtl.read_text(encoding="utf-8-sig") if args.rtl else None
            evaluate(
                report,
                lambda q, temperature=0.0, adapter_scale=1.0: (
                    generate(q, INSTRUCTION, temperature=temperature, adapter_scale=adapter_scale)
                    if mode == "qwen-rag"
                    else generate(q, INSTRUCTION)
                ),
                query,
                args,
                run,
                tb,
                top,
                args.tb_top or "tb_" + top,
                initial_rtl=seed,
                contract=contract,
            )
            if report["status"] == "passed":
                project = Path("quartus") / (top + ".qpf")
                report["project"] = project.as_posix()
                is_real_run = args.out.resolve() == (ROOT / "model_runs").resolve()
                report["flywheel"] = record_verified_run(
                    run, report, contract=contract, ingest_kb=is_real_run
                ) if is_real_run else {"recorded": False, "ingested_to_kb": False, "repair_pairs": 0}
                print("Mở project trong Quartus:", run / project, flush=True)
            return int(report["status"] != "passed")
    except (OSError, ValueError, RuntimeError, EOFError, subprocess.SubprocessError) as err:
        report.update(status="error", reason=str(err))
        print(str(err), file=sys.stderr)
        return 1
    finally:
        report["seconds"] = round(time.monotonic() - started, 3)
        write_json(run / "summary.json", report)
        print(report["status"], run / "summary.json", flush=True)
