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
from local_api import checkpoint_path, default_adapter_for, serve
from model_flow import ROOT, INSTRUCTION, OutputLimitError, api_generate, configure_console, evaluate, make_prompt, retrieve, write_json
from python_ref_oracle import (
    PYTHON_REF_FOR_HEADER_PLAN,
    PYTHON_REF_PLAN,
    reconcile_python_ref_oracle,
    render_handshake_testbench,
    is_model_written,
    second_reference,
)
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


def _parse_json_reply(reply: str):
    """Strip markdown fences or surrounding prose before parsing JSON output from LLM."""
    plan_text = (reply or "").strip()
    m_fence = re.search(r"```(?:json)?\s*\n?(.*?)```", plan_text, flags=re.S | re.I)
    if m_fence:
        plan_text = m_fence.group(1).strip()
    elif not plan_text.startswith("{"):
        s_idx, e_idx = plan_text.find("{"), plan_text.rfind("}")
        if s_idx != -1 and e_idx > s_idx:
            plan_text = plan_text[s_idx : e_idx + 1]
    return json.loads(plan_text)


def _is_oracle_fastpath_request(prompt_text: str) -> bool:
    """Detect well-specified requests covered by deterministic Python Oracles so planning extracts
    ONLY the compact module interface (~150 tokens) instead of generating 1,400 tokens of hand-computed JSON vectors.
    """
    p_fold = remove_vietnamese_accents(prompt_text).lower()
    if len(p_fold) < 60 or not re.search(r"\b(?:clk|clock|rst|reset|rst_n|port|dau vao|ngo vao|bang cong)\b", p_fold):
        return False

    # 1. Sync FIFO (not async / dual-clock)
    if re.search(r"\bfifo\b|hang doi", p_fold) and not re.search(r"\basyn\w*\b|bat dong bo|2\s*clock", p_fold):
        return True
    # 2. Up/Down counter (without parallel load)
    if re.search(r"len[_ ]?xuong|up[- _/]?down|(?:tang|len)[^.;\n]{0,25}(?:giam|xuong)", p_fold) and not re.search(r"\b(?:load|nap)\b", p_fold):
        return True
    # 3. Async-reset binary counter
    if (
        re.search(r"asynchronous|bat dong bo|khong dong bo|async reset", p_fold)
        and re.search(r"\b(?:bo dem|mach dem|dem|counter)\b", p_fold)
        and not re.search(r"\b(?:gray|bcd|mod)\b", p_fold)
    ):
        return True
    # 4. UART TX 8-N-1 (1 bit/cycle)
    if (
        re.search(r"\buart\b|\b8[- ]?n[- ]?1\b|\btx_serial\b", p_fold)
        and not re.search(r"\buart[_\s]*rx\b|\bbo thu\b|\brx_serial\b|\brx_data\b|\bparity\b", p_fold)
        and not re.search(r"\b(?:300|1200|2400|4800|9600|19200|38400|57600|115200|\d+\s*div|chia\s*(?:tan|he so)\s*[2-9]|clks_per_bit\s*[:=]\s*[2-9])\b", p_fold)
    ):
        return True
    # 5. 1-way Traffic Light (exclude intersection/sensor traffic lights)
    if (
        re.search(r"den giao thong|traffic light", p_fold)
        and not re.search(r"sensor|cam bien|nga tu|main street|duong phu|duong chinh", p_fold)
    ):
        return True
    # 6. N-digit Password Door Lock with explicit arrow sequence
    if (
        re.search(r"khoa\s*(?:cua|so|ma)|mat khau|password|safe\s*lock|digital\s*lock|combination\s*lock", p_fold)
        and re.search(r"\d+(?:\s*->\s*\d+){2,7}", p_fold)
    ):
        return True
    # 7. Small-cycle Button Debouncer
    if (
        re.search(r"debounc|chong\s*(?:doi|rung)|khu\s*rung", p_fold)
        and not re.search(r"2\s*(?:flip[- ]?flop|ff|tang\s*dong\s*bo)|synchronizer", p_fold)
    ):
        return True
    # 8. LED Blinker
    if re.search(r"nhap nhay|blink|dao\s*(?:trang thai|ngo ra)?\s*led|toggle\s*led", p_fold):
        return True
    # 9. Vending machine with explicit coin denominations / price
    if re.search(r"ban hang|ban nuoc|vending|lon nuoc", p_fold) and re.search(r"\bgia\b|\b01\b.*\b10\b|\bcoin\b", p_fold):
        return True
    # 10. Sequence Detector with explicit bit sequence
    if re.search(r"chuoi(?:\s+bit)?(?:\s+noi tiep)?\s+['\"]?[01]{3,8}['\"]?|sequence\s+['\"]?[01]{3,8}['\"]?", p_fold):
        return True
    # 11. Priority Encoder
    if re.search(r"priority encoder|ma hoa uu tien", p_fold):
        return True
    # 12. Barrel Shifter / Rotator
    if re.search(r"barrel.?shifter|dich vong|xoay tron|rotator", p_fold):
        return True
    # 13. Standard 8-Operation ALU
    if re.search(r"\balu\b|so hoc va logic", p_fold) and re.search(r"\bopcode\b", p_fold) and re.search(r"3'b000|\b000\b", p_fold):
        return True
    return False


def _is_python_ref_fastpath_request(prompt_text: str) -> bool:
    """Detect detailed hardware specs outside the fixed Tier-1 Oracles (including multi-cycle start/done
    handshakes) so planning synthesizes a compact Python golden reference instead of manual JSON tables.
    """
    if _is_long_horizon_request(prompt_text):
        return False
    p_fold = remove_vietnamese_accents(prompt_text).lower()
    has_ports = bool(
        re.search(
            r"bang cong|port list|\|\s*input\s*\||\b(?:clk|clock)\b.*\b(?:output|ngo ra|dau ra)\b|\b(?:ngo vao|dau vao|inputs?)\b.*\b(?:ngo ra|dau ra|outputs?)\b",
            p_fold,
            flags=re.S,
        )
    )
    if len(p_fold) >= 120 and has_ports:
        return True
    if len(p_fold) >= 60 and re.search(r"\bstart\b", p_fold) and re.search(r"\bdone\b", p_fold):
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
            fb_obj = _parse_json_reply(fb_reply)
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
    fast_oracle = (not external_bench) and _is_oracle_fastpath_request(prompt)
    fast_pyref = (not external_bench) and (not fast_oracle) and _is_python_ref_fastpath_request(prompt)
    instructions = INTERFACE_ONLY_PLAN if fast_oracle else (PYTHON_REF_PLAN if fast_pyref else PLAN)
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
        report.pop("oracle_reconciled", None)  # a rejected plan's oracle says nothing about the next plan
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
            plan = _parse_json_reply(reply)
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
                # The oracles below compare widths, so a null width must be a retry, not a crash.
                for group in ("inputs", "outputs"):
                    if isinstance(plan.get(group), dict):
                        for port, port_w in plan[group].items():
                            if type(port_w) is not int:
                                raise ValueError(f"Độ rộng không hợp lệ: {port}")
                # A FIFO header without write/read controls matches no oracle and would pass on smoke checks alone.
                if (
                    not external_bench
                    and failures < 2
                    and "fifo" in str(plan.get("top")).lower()
                    and isinstance(plan.get("inputs"), dict)
                    and not all(
                        any(re.search(pat, port, re.I) for port in plan["inputs"])
                        for pat in (r"wr|we|write|push|en_w|ghi", r"rd|read|ren|_re|re$|pop|en_r|doc")
                    )
                ):
                    raise ValueError(
                        "FIFO thiếu cổng điều khiển ghi/đọc. Unless the request names other ports, use inputs "
                        "wr_en, rd_en, din and outputs dout, full, empty."
                    )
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
                record_sync_reset(plan, prompt)
                r_sig = plan.get("synchronous_reset") or (
                    plan["asynchronous_reset"].get("name") if isinstance(plan.get("asynchronous_reset"), dict) else None
                )
                r_act = (
                    0
                    if (not plan.get("synchronous_reset") and isinstance(plan.get("asynchronous_reset"), dict) and plan["asynchronous_reset"].get("edge") == "negedge")
                    else 1
                )
                # Only drop idle half-cycle rows when planner strictly used binary {0, 1} clk toggling
                # (NOT cycle indices like 0, 1, 2, 3, 4) AND dropping them preserves reset initialization.
                if clk_port not in plan.get("outputs", {}):
                    clk_vals = [
                        cs["in"].get(clk_port)
                        for cs in plan["cases"]
                        if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and clk_port in cs["in"]
                    ]
                    if set(clk_vals) == {0, 1}:
                        active_only = [
                            cs for cs in plan["cases"]
                            if not (isinstance(cs, dict) and isinstance(cs.get("in"), dict) and cs["in"].get(clk_port) == (1 - active_clk_val))
                        ]
                        had_reset = bool(
                            r_sig and any(isinstance(cs, dict) and isinstance(cs.get("in"), dict) and cs["in"].get(r_sig) == r_act for cs in plan["cases"])
                        )
                        keeps_reset = bool(
                            not had_reset or any(isinstance(cs, dict) and isinstance(cs.get("in"), dict) and cs["in"].get(r_sig) == r_act for cs in active_only)
                        )
                        if len(active_only) >= 2 and keeps_reset:
                            plan["cases"] = active_only
                    for item in plan["cases"]:
                        if isinstance(item, dict) and isinstance(item.get("in"), dict):
                            item["in"].pop(clk_port, None)
                # Enforce explicit reset output values stated in the prompt's reset clause (e.g. `rst=1 đưa ... unlock=0`)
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
                    # Few planned rows may hold wr_en constant, yet a FIFO or RAM without it cannot be built.
                    if re.search(r"(?:^|_)(?:w|r|wr|rd|we|re|write|read|push|pop)_?(?:en|enable)?(?:_|$)", in_p, re.I):
                        continue
                    if not re.search(r"\b" + re.escape(in_p) + r"\b", prompt, re.I):
                        vals_seen = {
                            cs["in"].get(in_p)
                            for cs in plan["cases"]
                            if isinstance(cs, dict) and isinstance(cs.get("in"), dict) and in_p in cs["in"]
                        }
                        # An interface-only plan has no rows yet: that is no evidence that wr_en/rd_en are unused.
                        if plan["cases"] and len(vals_seen) <= 1:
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
            if isinstance(plan, dict) and plan.get("python_ref") and not report.get("oracle_reconciled"):
                try:
                    if reconcile_python_ref_oracle(plan, prompt):
                        report["oracle_reconciled"] = True
                        report["oracle_source"] = plan.get("oracle_source", "python_ref")
                        if fast_pyref:
                            report["plan_fastpath"] = True
                except ValueError as py_err:
                    if fast_pyref and failures == 0:
                        raise ValueError(f"python_ref error: {py_err}") from py_err
                    if fast_pyref:
                        fast_pyref = False
                        instructions = PLAN
                    raise

            if (
                (fast_oracle or fast_pyref)
                and isinstance(plan, dict)
                and not plan.get("cases")
                and plan.get("verification_mode") not in ("smoke_vectors", "python_handshake")
            ):
                fast_oracle = False
                fast_pyref = False
                instructions = PLAN
                correction = ""
                continue
            validate_contract(plan, external_bench=external_bench)
            record_sync_reset(plan, prompt)
            if report.get("oracle_reconciled"):
                plan["oracle_reconciled"] = True
                if fast_oracle or fast_pyref:
                    report["plan_fastpath"] = True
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
                fb_obj = _parse_json_reply(fb_reply)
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
            # Try general sandboxed Python Golden Reference rescue before falling back to smoke_vectors!
            try:
                attempt += 1
                hdr_json = json.dumps(
                    {k: best_header.get(k) for k in ("top", "behavior", "inputs", "outputs", "clock", "synchronous_reset", "asynchronous_reset")},
                    ensure_ascii=False,
                )
                hdr_prompt = prompt + "\nAgreed interface JSON:\n" + hdr_json
                try:
                    py_reply, py_usage = generate(hdr_prompt, PYTHON_REF_FOR_HEADER_PLAN, True, temperature=0.0)
                except TypeError:
                    py_reply, py_usage = generate(hdr_prompt, PYTHON_REF_FOR_HEADER_PLAN, True)
                report["planning_usage"].append(py_usage)
                (run / f"plan-{attempt}-pyref-rescue.txt").write_text(py_reply, encoding="utf-8")
                py_obj = _parse_json_reply(py_reply)
                if isinstance(py_obj, dict) and py_obj.get("python_ref"):
                    py_probe = dict(best_header)
                    for k in ("ref_mode", "handshake", "python_ref", "stimuli"):
                        if k in py_obj:
                            py_probe[k] = py_obj[k]
                    if reconcile_python_ref_oracle(py_probe, prompt):
                        record_sync_reset(py_probe, prompt)
                        report["oracle_reconciled"] = True
                        report["oracle_source"] = py_probe.get("oracle_source", "python_ref")
                        report["plan_fallback"] = "python_ref_rescue"
                        py_probe["oracle_reconciled"] = True
                        return py_probe, prompt
            except (Exception, StopIteration):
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
    adapter = args.adapter or os.getenv("TKLLS_RTL_LORA") or default_adapter_for(args.qwen)
    if mode == "auto":
        mode = "api-rag" if os.getenv("OPENAI_API_KEY") and not (args.adapter or os.getenv("TKLLS_RTL_LORA")) else "qwen-rag"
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
            service = serve(args.qwen, args.gpu_layers, run, adapter)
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
            elif contract.get("verification_mode") == "python_handshake":
                tb.write_text(render_handshake_testbench(contract), encoding="ascii")
                report["testbench"] = "python_handshake_tb"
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

            def generate_rtl(q, temperature=0.0, adapter_scale=1.0):
                if mode == "qwen-rag":
                    return generate(q, INSTRUCTION, temperature=temperature, adapter_scale=adapter_scale)
                return generate(q, INSTRUCTION)

            generate_rtl.parallel = getattr(generate, "parallel", 1)
            model_written = is_model_written(contract)
            evaluate(
                report,
                generate_rtl,
                query,
                args,
                run,
                tb,
                top,
                args.tb_top or "tb_" + top,
                initial_rtl=seed,
                contract=contract,
                arbiter=(lambda: second_reference(contract, prompt, generate)) if model_written and not (args.tb or seed) else None,
            )
            if report["status"] == "passed":
                if report.get("adjudicated") == "second_reference_vote":
                    contract = json.loads((run / "contract.json").read_text(encoding="utf-8"))
                project = Path("quartus") / (top + ".qpf")
                report["project"] = project.as_posix()
                is_real_run = args.out.resolve() == (ROOT / "model_runs").resolve()
                can_ingest_kb = (
                    is_real_run
                    and report.get("testbench") in ("contract_vectors", "python_handshake_tb", "supplied")
                    and not report.get("adjudicated")
                    and not report.get("stress_warning")
                )
                report["flywheel"] = record_verified_run(
                    run, report, contract=contract, ingest_kb=can_ingest_kb
                ) if is_real_run else {"recorded": False, "ingested_to_kb": False, "repair_pairs": 0}
                if report.get("stress_warning"):
                    print(
                        "[CẢNH BÁO] Mạch đạt mọi ca kiểm thử chính nhưng lệch mô hình tham chiếu ở kịch bản ngẫu nhiên: "
                        f"{report['stress_warning']}. Kiểm tra xem đặc tả có quy định trường hợp này không.",
                        flush=True,
                    )
                if report.get("adjudicated") == "second_reference_vote":
                    print(
                        "[CẢNH BÁO] Oracle đầu tiên bị bác bỏ: RTL khớp với oracle độc lập thứ hai (biểu quyết 2/3). "
                        "Nên xem lại testbench.v trước khi nạp FPGA.",
                        flush=True,
                    )
                elif report.get("adjudicated"):
                    print(
                        "[CẢNH BÁO] Mạch vượt qua bằng chế độ dự phòng (consensus_smoke_verified, chưa có Oracle). "
                        "Nên kiểm tra lại logic xung/chu kỳ trong file .v trước khi nạp FPGA.",
                        flush=True,
                    )
                elif report.get("testbench") == "smoke_vectors":
                    report["verification_warning"] = "smoke_vectors_only"
                    print(
                        "[CẢNH BÁO] Mạch mới chỉ vượt qua kiểm tra sơ bộ (smoke_vectors — chống X/Z & kiểm tra reset), "
                        "CHƯA kiểm chứng đúng chức năng toán học từng chu kỳ. Hãy kiểm tra lại bằng --tb độc lập!",
                        flush=True,
                    )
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
