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
    INTERFACE_ONLY_PLAN,
    PLAN,
    identifier,
    reconcile_combinational_oracle,
    reconcile_sequential_oracle,
    record_sync_reset,
    render_smoke_testbench,
    render_testbench,
    validate_contract,
)
from flywheel import record_verified_run
from local_api import checkpoint_path, serve
from model_flow import ROOT, INSTRUCTION, OutputLimitError, api_generate, configure_console, evaluate, make_prompt, retrieve, write_json
from spec_analyzer import remove_vietnamese_accents

_Q_FILLER = {
    "ban", "muon", "cho", "hoi", "vui", "long", "biet", "la", "gi", "nao", "bao", "nhieu",
    "co", "phai", "khong", "hay", "hoac", "cua", "trong", "mach", "module", "thiet", "ke",
    "dau", "vao", "ra", "ngo", "tin", "hieu", "cong", "chan", "port", "theo", "voi", "khi",
}


def _question_sig(q: str) -> tuple[str, set[str]]:
    folded = remove_vietnamese_accents(q).lower()
    folded = re.sub(r"^(?:dau\s+(?:vao|ra)|ngo\s+(?:vao|ra)|tin\s+hieu|cong|chan|port)\s+", "", folded.strip(" ?.!:;,"))
    norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9_]+", " ", folded)).strip()
    toks = {t for t in norm.split() if len(t) >= 2 and t not in _Q_FILLER}
    return norm, toks


def _is_redundant_question(q: str, prompt_text: str, answered_sigs: list[tuple[str, set[str]]]) -> bool:
    q_fold = remove_vietnamese_accents(q).lower()
    p_fold = remove_vietnamese_accents(prompt_text).lower()

    # 1. Port naming or speculative unrequested extra port questions
    if re.search(
        r"(?:ten (?:cua )?(?:port|cong|chan)|(?:port|cong|chan).*?(?:ten (?:la )?gi|dat ten)|port name|"
        r"(?:can co|co them|them)\s+(?:ngo|cong|chan|port|tin hieu).*?\bkhac\b)",
        q_fold,
    ):
        return True

    # 2. Fuzzy duplicate of an already-answered question (prevents rephrased or punctuation-variant loops)
    q_norm, q_toks = _question_sig(q)
    for a_norm, a_toks in answered_sigs:
        if q_norm == a_norm:
            return True
        if len(q_toks) >= 2 and len(a_toks) >= 2:
            overlap = len(q_toks & a_toks) / float(min(len(q_toks), len(a_toks)))
            if overlap >= 0.72:
                return True

    # 3. Yes/No confirmation ("... có phải là ... không?") about a port/signal ALREADY named in the prompt
    if re.search(r"\bco phai\b.*\bkhong\b", q_fold):
        cand_ids = [
            tok for tok in re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", q)
            if tok.lower() not in {"bit", "clk_mhz", "uart", "spi", "fsm", "module", "verilog", "reset", "clock"}
            and ("_" in tok or tok.lower() in {"clk", "rst", "en", "din", "dout", "tx", "rx", "q", "y", "a", "b"})
        ]
        if cand_ids and any(re.search(r"\b" + re.escape(cid) + r"\b", prompt_text, re.I) for cid in cand_ids):
            return True

    # 4. Serial vs Parallel question when mode/protocol is ALREADY unambiguous in prompt
    if re.search(r"\b(?:serial|noi tiep)\b.*\b(?:parallel|song song)\b|\b(?:parallel|song song)\b.*\b(?:serial|noi tiep)\b", q_fold):
        if re.search(
            r"\b(?:uart|spi|i2c|8n1|8-n-1|tx_serial|rx_serial|serial|parallel|sipo|piso)\b|noi tiep|song song",
            p_fold,
        ):
            return True

    # 5. UART baud / bit-rate question when bit-per-clock or baud is already stated, or when no MHz clock is given
    if re.search(r"toc do truyen|baud|bit\s*(?:moi|/)\s*giay|\bbps\b", q_fold):
        if re.search(r"moi chu ky|\b1\s*bit\b|clks_per_bit|\bbaud\b|\bbps\b|\d+\s*div|chia\s*(?:tan|he so)", p_fold):
            return True
        if "uart" in p_fold and not re.search(r"\b\d+(?:\.\d+)?\s*(?:mhz|khz|hz)\b", p_fold):
            return True

    return False


def _normalize_plan_header(plan: dict, prompt: str) -> None:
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
    clock = plan.get("clock")
    if clock is None:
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
    elif isinstance(clock, dict) and isinstance(clock.get("edge"), str):
        edge = clock["edge"].strip().lower()
        clock["edge"] = {
            "rising": "posedge",
            "falling": "negedge",
            "rising edge": "posedge",
            "falling edge": "negedge",
        }.get(edge, edge)
        record_sync_reset(plan, prompt)


def _align_user_port_names(plan: dict, prompt: str) -> None:
    """If the user explicitly named a single data input/output (e.g. 'Ngõ vào bcd (4 bit)')
    and the planner substituted a generic template name ('din'/'dout'/'y') absent from the prompt,
    restore the user's exact port identifier across inputs/outputs, oracle, and cases.
    """
    inputs = plan.get("inputs")
    outputs = plan.get("outputs")
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        return
    p_fold = remove_vietnamese_accents(prompt)
    clk_name = plan["clock"].get("name") if isinstance(plan.get("clock"), dict) else None
    rst_ports = {plan.get("synchronous_reset")}
    if isinstance(plan.get("asynchronous_reset"), dict):
        rst_ports.add(plan["asynchronous_reset"].get("name"))

    non_ctrl_in = [p for p in inputs if p != clk_name and p not in rst_ports]
    if len(non_ctrl_in) == 1 and non_ctrl_in[0].lower() in {"din", "data_in", "in_data", "x", "in_val"}:
        old_in = non_ctrl_in[0]
        if not re.search(r"\b" + re.escape(old_in) + r"\b", prompt, re.I):
            m_in = re.search(
                r"(?:ngo\s+vao|dau\s+vao|inputs?)\s*(?::\s*)?(?:wire\s+|reg\s+)?(?:\[\s*\d+\s*:\s*\d+\s*\]\s*)?([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\(|:|\[|\d)",
                p_fold,
                re.I,
            )
            if m_in:
                # Slice from original prompt if same length, else use matched identifier
                u_in = prompt[m_in.start(1) : m_in.end(1)] if len(prompt) == len(p_fold) else m_in.group(1)
                if u_in.lower() not in {"clk", "clock", "rst", "reset", "rst_n", "bit", "khong"} and u_in not in inputs and u_in not in outputs:
                    try:
                        identifier(u_in)
                        inputs[u_in] = inputs.pop(old_in)
                        if isinstance(plan.get("oracle"), dict):
                            plan["oracle"] = {
                                ok: re.sub(r"\b" + re.escape(old_in) + r"\b", u_in, str(ov))
                                for ok, ov in plan["oracle"].items()
                            }
                        for cs in plan.get("cases") or []:
                            if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and old_in in cs["in"]:
                                cs["in"][u_in] = cs["in"].pop(old_in)
                    except ValueError:
                        pass

    if len(outputs) == 1 and next(iter(outputs)).lower() in {"dout", "out_data", "y", "result", "out_val"}:
        old_out = next(iter(outputs))
        if not re.search(r"\b" + re.escape(old_out) + r"\b", prompt, re.I):
            m_out = re.search(
                r"(?:ngo\s+ra|dau\s+ra|outputs?)\s*(?::\s*)?(?:wire\s+|reg\s+)?(?:\[\s*\d+\s*:\s*\d+\s*\]\s*)?([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\(|:|\[|\d)",
                p_fold,
                re.I,
            )
            if m_out:
                u_out = prompt[m_out.start(1) : m_out.end(1)] if len(prompt) == len(p_fold) else m_out.group(1)
                if u_out.lower() not in {"bit", "khong"} and u_out not in inputs and u_out not in outputs:
                    try:
                        identifier(u_out)
                        outputs[u_out] = outputs.pop(old_out)
                        if isinstance(plan.get("oracle"), dict) and old_out in plan["oracle"]:
                            plan["oracle"][u_out] = plan["oracle"].pop(old_out)
                        for cs in plan.get("cases") or []:
                            if isinstance(cs, dict):
                                for fld in ("out", "before"):
                                    if isinstance(cs.get(fld), dict) and old_out in cs[fld]:
                                        cs[fld][u_out] = cs[fld].pop(old_out)
                    except ValueError:
                        pass


def _is_long_horizon_request(prompt_text: str) -> bool:
    """Detect designs whose fundamental period exceeds the 20-cycle JSON table (e.g. 9600-baud @ 50 MHz = 5208 cycles/bit,
    millisecond debouncers, or large frequency dividers >= 32 cycles) so planning goes straight to interface + smoke_vectors.
    """
    p_fold = remove_vietnamese_accents(prompt_text).lower()
    if re.search(r"\b(?:300|1200|2400|4800|9600|19200|38400|57600|115200)\s*baud\b|\bbaud\s*(?:rate\s*)?(?:=|:)?\s*(?:9600|19200|38400|57600|115200)\b", p_fold):
        return True
    for m in re.finditer(r"(?:he so chia|chia tan|clks_per_bit|stable_cycles|chu ky(?:\s*clock)?\s*moi\s*bit)\s*(?:=|:|la)?\s*(\d+)|(\d+)\s*chu\s*ky", p_fold):
        n_cyc = int(m.group(1) or m.group(2))
        if n_cyc >= 32:
            return True
    if re.search(r"\b\d+\s*mhz\b", p_fold) and re.search(r"\b\d+\s*(?:ms|giay|hz|khz)\b", p_fold) and not re.search(r"1\s*bit\s*moi\s*chu\s*ky", p_fold):
        return True
    return False


def plan_design(prompt, generate, run, report, external_bench=False):
    if not external_bench and _is_long_horizon_request(prompt):
        try:
            try:
                fb_reply, fb_usage = generate(prompt, INTERFACE_ONLY_PLAN, True, temperature=0.0)
            except TypeError:
                fb_reply, fb_usage = generate(prompt, INTERFACE_ONLY_PLAN, True)
            report["planning_usage"].append(fb_usage)
            (run / "plan-1-long-horizon.txt").write_text(fb_reply, encoding="utf-8")
            fb_obj = json.loads(fb_reply)
            if isinstance(fb_obj, dict) and not fb_obj.get("questions"):
                _normalize_plan_header(fb_obj, prompt)
                _align_user_port_names(fb_obj, prompt)
                fb_obj["cases"] = []
                fb_obj["verification_mode"] = "smoke_vectors"
                record_sync_reset(fb_obj, prompt)
                validate_contract(fb_obj, external_bench=True)
                report["plan_fallback"] = "long_horizon_smoke_vectors"
                return fb_obj, prompt
        except Exception:
            pass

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
    answered_sigs: list[tuple[str, set[str]]] = []
    best_header: dict | None = None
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
                questions = [q for q in questions if not _is_redundant_question(q, prompt, answered_sigs)]
                normalized = remove_vietnamese_accents(prompt)
                if (
                    not questions
                    and not answered_sigs
                    and "dem so bit 1" in normalized
                    and not re.search(r"noi tiep|song song|tung bit|mot bit|moi canh|cung luc|\d+\s*bit", normalized)
                ):
                    questions = ["Bạn muốn đếm trong một từ dữ liệu song song hay đếm từng bit theo clock?"]
                if not questions:
                    failures += 1
                    correction = (
                        "\nDo NOT ask confirmation questions about already-specified ports, serial/parallel mode, or baud rate"
                        + (f" and do NOT repeat {json.dumps(sorted(answered), ensure_ascii=False)}" if answered else "")
                        + ". Choose defaults if needed and return the complete design JSON now."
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
                for q in questions:
                    answered.add(q.casefold().strip(" ?."))
                    answered_sigs.append(_question_sig(q))
                prompt += "\nClarification: " + " ".join(questions) + "\nLatest user requirement: " + answer
                (run / "request.txt").write_text(prompt, encoding="utf-8")
                correction = ""
                failures = 0
                continue

            if isinstance(plan, dict):
                _normalize_plan_header(plan, prompt)
                _align_user_port_names(plan, prompt)
                # Snapshot valid interface header in case multi-cycle vector synthesis fails after all retries
                try:
                    hdr_copy = {
                        k: (dict(plan[k]) if isinstance(plan.get(k), dict) else plan.get(k))
                        for k in ("top", "behavior", "inputs", "outputs", "clock", "synchronous_reset", "asynchronous_reset")
                    }
                    hdr_copy["cases"] = []
                    validate_contract(hdr_copy, external_bench=True)
                    best_header = hdr_copy
                except Exception:
                    pass

            # A newly powered sequential DUT has no known state until its first edge.
            # Drop only the planner's guessed pre-edge observation, preserving every post-edge check.
            if isinstance(plan, dict) and plan.get("clock") and isinstance(plan.get("cases"), list) and plan["cases"]:
                first = plan["cases"][0]
                if isinstance(first, dict) and first.pop("before", None) is not None:
                    report["plan_note"] = "Bỏ kỳ vọng trước cạnh clock đầu tiên vì trạng thái ban đầu chưa xác định."
            clock = plan.get("clock") if isinstance(plan, dict) else None
            if clock is None and isinstance(plan, dict):
                if reconcile_combinational_oracle(plan, prompt):
                    report["oracle_reconciled"] = True
            if isinstance(clock, dict) and isinstance(clock.get("name"), str) and isinstance(plan.get("cases"), list):
                clk_port = clock["name"]
                active_clk_val = 0 if clock.get("edge") == "negedge" else 1
                # If planner explicitly alternated clk=0 and clk=1 half-cycles, keep active-edge cycles before popping clk
                if clk_port not in plan.get("outputs", {}):
                    clk_vals = [
                        cs["in"].get(clk_port)
                        for cs in plan["cases"]
                        if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and clk_port in cs["in"]
                    ]
                    if 0 in clk_vals and 1 in clk_vals:
                        active_only = [
                            cs for cs in plan["cases"]
                            if not (isinstance(cs, dict) and isinstance(cs.get("in"), dict) and cs["in"].get(clk_port) == (1 - active_clk_val))
                        ]
                        if len(active_only) >= 2:
                            plan["cases"] = active_only
                    for item in plan["cases"]:
                        if isinstance(item, dict) and isinstance(item.get("in"), dict):
                            item["in"].pop(clk_port, None)
                record_sync_reset(plan, prompt)
                # Enforce explicit reset output values stated in the prompt's reset clause (e.g. `rst=1 đưa ... unlock=0`)
                r_sig = plan.get("synchronous_reset") or (
                    plan["asynchronous_reset"].get("name") if isinstance(plan.get("asynchronous_reset"), dict) else None
                )
                r_act = (
                    0
                    if (not plan.get("synchronous_reset") and isinstance(plan.get("asynchronous_reset"), dict) and plan["asynchronous_reset"].get("edge") == "negedge")
                    else 1
                )
                if r_sig and isinstance(plan.get("outputs"), dict):
                    rst_clause_m = re.search(r"reset[^.;\n]*", prompt, re.I)
                    if rst_clause_m:
                        rst_clause = rst_clause_m.group(0)
                        for out_p, out_w in plan["outputs"].items():
                            mv = re.search(r"\b" + re.escape(out_p) + r"\s*=\s*(\d+)\b", rst_clause)
                            if mv:
                                exp_rv = int(mv.group(1))
                                if 0 <= exp_rv < (1 << out_w):
                                    for cs in plan["cases"]:
                                        if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and cs["in"].get(r_sig) == r_act and isinstance(cs.get("out"), dict):
                                            cs["out"][out_p] = exp_rv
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
                            if len(cleaned_cases) + (len(plan["cases"]) - idx - 1) >= 2:
                                continue
                        cleaned_cases.append(cur)
                    plan["cases"] = cleaned_cases
            validate_contract(plan, external_bench=external_bench)
            record_sync_reset(plan, prompt)
            if report.get("oracle_reconciled"):
                plan["oracle_reconciled"] = True
            return plan, prompt
        except (ValueError, json.JSONDecodeError) as err:
            failures += 1
            brief_prev = reply[:600]
            if isinstance(locals().get("plan"), dict):
                header_preview = {k: plan.get(k) for k in ("top", "inputs", "outputs", "clock", "synchronous_reset")}
                brief_prev = json.dumps(header_preview, ensure_ascii=False)
            correction = (
                f"\nFix the JSON plan (do NOT ask questions; return the complete corrected design JSON with integer port widths). "
                f"Validator error: {err}\nPrevious header: {brief_prev}"
            )

    # Resilient Fallback: for complex multi-cycle protocols/timers/FIFOs where hand-computed JSON vectors fail,
    # recover via interface-only extraction + self-checking structural/reset/X-free smoke testbench!
    if not external_bench:
        if best_header is None:
            try:
                attempt += 1
                try:
                    fb_reply, fb_usage = generate(prompt, INTERFACE_ONLY_PLAN, True, temperature=0.0)
                except TypeError:
                    fb_reply, fb_usage = generate(prompt, INTERFACE_ONLY_PLAN, True)
                report["planning_usage"].append(fb_usage)
                (run / f"plan-{attempt}-fallback.txt").write_text(fb_reply, encoding="utf-8")
                fb_obj = json.loads(fb_reply)
                if isinstance(fb_obj, dict) and not fb_obj.get("questions"):
                    _normalize_plan_header(fb_obj, prompt)
                    _align_user_port_names(fb_obj, prompt)
                    fb_obj["cases"] = []
                    validate_contract(fb_obj, external_bench=True)
                    best_header = fb_obj
            except (Exception, StopIteration):
                best_header = None
        if best_header is not None:
            # Give deterministic sequential oracle one chance on the clean header (e.g. UART TX 8-N-1) before smoke mode!
            probe = dict(best_header)
            probe["cases"] = []
            if probe.get("clock") and reconcile_sequential_oracle(probe, prompt):
                if probe.get("verification_mode") == "smoke_vectors":
                    record_sync_reset(probe, prompt)
                    validate_contract(probe, external_bench=True)
                    report["plan_fallback"] = "smoke_vectors"
                    return probe, prompt
                try:
                    validate_contract(probe)
                    record_sync_reset(probe, prompt)
                    report["oracle_reconciled"] = True
                    probe["oracle_reconciled"] = True
                    return probe, prompt
                except ValueError:
                    pass
            best_header["cases"] = []
            best_header["verification_mode"] = "smoke_vectors"
            record_sync_reset(best_header, prompt)
            validate_contract(best_header, external_bench=True)
            report["plan_fallback"] = "smoke_vectors"
            return best_header, prompt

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
            elif contract.get("verification_mode") == "smoke_vectors":
                tb.write_text(render_smoke_testbench(contract), encoding="ascii")
                report["testbench"] = "smoke_vectors"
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
                exclude_top_name=False,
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
                can_ingest_kb = (
                    is_real_run
                    and report.get("testbench") in ("contract_vectors", "supplied")
                    and not report.get("adjudicated")
                )
                report["flywheel"] = record_verified_run(
                    run, report, contract=contract, ingest_kb=can_ingest_kb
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
