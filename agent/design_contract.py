"""Turn a finite verification plan into a self-checking bench, without executing arbitrary model code.
Includes a restricted AST arithmetic/bitwise oracle evaluator so combinational expected outputs are
computed deterministically by Python rather than mental binary arithmetic by a small LLM.
"""
import ast
import math
import re
from spec_analyzer import remove_vietnamese_accents

VERILOG_KEYWORDS = {
    "always", "and", "assign", "automatic", "begin", "buf", "bufif0", "bufif1", "case", "casex", "casez",
    "cmos", "config", "deassign", "default", "defparam", "design", "disable", "edge", "else", "end",
    "endcase", "endconfig", "endfunction", "endgenerate", "endmodule", "endprimitive", "endspecify",
    "endtable", "endtask", "event", "for", "force", "forever", "fork", "function", "generate", "genvar",
    "highz0", "highz1", "if", "ifnone", "incdir", "include", "initial", "inout", "input", "instance",
    "integer", "join", "large", "liblist", "library", "localparam", "macromodule", "medium", "module",
    "nand", "negedge", "nmos", "nor", "noshowcancelled", "not", "notif0", "notif1", "or", "output",
    "parameter", "pmos", "posedge", "primitive", "pull0", "pull1", "pulldown", "pullup", "pulsestyle_onevent",
    "pulsestyle_ondetect", "rcmos", "real", "realtime", "reg", "release", "repeat", "rnmos", "rpmos",
    "rtran", "rtranif0", "rtranif1", "scalared", "showcancelled", "signed", "small", "specify", "specparam",
    "strong0", "strong1", "supply0", "supply1", "table", "task", "time", "tran", "tranif0", "tranif1",
    "tri", "tri0", "tri1", "triand", "trior", "trireg", "unsigned", "use", "uwire", "vectored", "wait",
    "wand", "weak0", "weak1", "while", "wire", "wor", "xnor", "xor", "logic", "bit", "byte", "int",
}

PLAN = """Read the user's Vietnamese or English hardware request. Return one JSON object, no markdown.
If a missing or contradictory behavioral requirement affects what outputs are correct, return ONLY
{"questions":["a specific short question in Vietnamese"]}. Infer the necessary ports from behavior.
Choose meaningful port names such as din, a, b, clk, rst, count, y unless the user explicitly supplied other names.
Do not ask the user to name ports, count ports or choose a module name.
For "đếm số bit 1 được nhập vào", ask about serial versus parallel ONLY if the user has not specified it.
If the user specifies "parallel" / "song song" without mentioning a clock, make it purely combinational (clock: null, no clk/rst ports, default din width 8 bits and count width 4 bits unless specified).
For conflicting clarifications, follow the latest explicit user requirement.
Support a single synthesizable Verilog-2001 module, combinational or single clock, with unsigned bit vectors.
For an unsupported design explain via questions what smaller block to specify.
Otherwise use exactly this shape:
{"top":"name","behavior":"short Vietnamese description matching combinational or clocked nature",
"inputs":{"din":8},"outputs":{"count":4},"clock":null,"synchronous_reset":null,"asynchronous_reset":null,
"oracle":{"count":"bit_count(din)"},
"cases":[{"in":{"din":0},"out":{"count":0}},{"in":{"din":7},"out":{"count":3}}]}
Values in inputs and outputs are integer bit widths. For sequential designs include the clock in inputs,
set clock to {"name":"clk","edge":"posedge","mhz":null} (use frequency only if specified), and set "oracle": null.
For purely combinational designs (clock is null), NEVER mention reset or cycle latency in behavior, and optionally
provide "oracle" mapping each output port to a pure integer expression over input names using ONLY +, -, *, //, %,
&, |, ^, ~, <<, >>, comparisons, conditional (x if cond else y), and functions bit_count(x), min(a,b), max(a,b), abs(x), gray(x).
For synchronous reset set "synchronous_reset" to its input port name; otherwise set it to null.
For asynchronous reset set "asynchronous_reset" to {"name":"rst_n","edge":"negedge"} (or "posedge" for active-high); otherwise null.
Each case drives ALL non-clock inputs, then applies ONE active edge (unless combinational), then checks
ALL outputs. Values are unsigned JSON integers in range. Cases run in order from power-up; initialize
by reset if present. Optionally add "before":{"output":value} to check a known value just before
the active edge. For synchronous resets, include a before check when resetting a nonzero state.
Use 2-20 concrete cases. Do not output HDL, tests in prose or placeholders.
All cases form ONE continuous simulation. Never set an output in "in". The initial outputs are unknown.
If the validator asks for a correction, return a complete corrected design JSON.
Preserve explicitly requested names and widths."""


def identifier(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", value)
        or value.lower() in VERILOG_KEYWORDS
    ):
        raise ValueError(f"Tên module/cổng Verilog không hợp lệ hoặc trùng từ khóa: {value!r}")


_SAFE_FUNCS = {
    "bit_count": lambda x: int(x).bit_count(),
    "popcount": lambda x: int(x).bit_count(),
    "min": min,
    "max": max,
    "abs": abs,
    "gray": lambda x: int(x) ^ (int(x) >> 1),
    "int": int,
}

_ALLOWED_AST = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.FloorDiv,
    ast.Mod,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.Invert,
    ast.LShift,
    ast.RShift,
    ast.UAdd,
    ast.USub,
    ast.Not,
    ast.And,
    ast.Or,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
)


def _normalize_oracle_syntax(expr: str) -> str:
    """Translate common Verilog/C arithmetic idioms into valid Python integer expressions before AST validation."""
    s = expr.strip()
    # Convert sized Verilog literals: 8'd255, 4'hF, 4'b1010
    s = re.sub(r"\b\d+'[dD]([0-9_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 10)), s)
    s = re.sub(r"\b\d+'[hH]([0-9a-fA-F_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 16)), s)
    s = re.sub(r"\b\d+'[bB]([01_]+)\b", lambda m: str(int(m.group(1).replace("_", ""), 2)), s)
    # Convert C/Verilog logical operators and single slash integer division
    s = s.replace("&&", " and ").replace("||", " or ")
    s = re.sub(r"!(?!=)", " not ", s)
    s = re.sub(r"(?<!/)/(?!/|=)", "//", s)
    # Convert flat ternary `cond ? a : b` (iteratively from right for nested ternaries)
    for _ in range(4):
        if "?" not in s or ":" not in s:
            break
        m = re.search(r"([^?:]+)\?([^?:]+):([^?:]+)$", s)
        if not m:
            break
        cond, tr, fa = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        s = s[: m.start()] + f"(({tr}) if ({cond}) else ({fa}))"
    return s


def safe_eval_expr(expr: str, env: dict[str, int]) -> int:
    """Safely evaluate a restricted integer arithmetic/bitwise AST expression without `eval` risks."""
    if not isinstance(expr, str) or len(expr) > 300:
        raise ValueError("Biểu thức oracle không hợp lệ.")
    norm_expr = _normalize_oracle_syntax(expr)
    tree = ast.parse(norm_expr, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST):
            raise ValueError(f"Phép toán không được phép trong oracle: {type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS or node.keywords:
                raise ValueError("Hàm gọi trong oracle không nằm trong danh sách an toàn.")
        elif isinstance(node, ast.Name):
            if node.id not in env and node.id not in _SAFE_FUNCS:
                raise ValueError(f"Biến không xác định trong oracle: {node.id}")
        elif isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, bool)):
                raise ValueError("Oracle chỉ chấp nhận hằng số nguyên.")

    def _eval(n):
        if isinstance(n, ast.Expression):
            return _eval(n.body)
        if isinstance(n, ast.Constant):
            return int(n.value)
        if isinstance(n, ast.Name):
            return int(env[n.id])
        if isinstance(n, ast.UnaryOp):
            v = _eval(n.operand)
            if isinstance(n.op, ast.Invert):
                return ~v
            if isinstance(n.op, ast.USub):
                return -v
            if isinstance(n.op, ast.UAdd):
                return +v
            if isinstance(n.op, ast.Not):
                return int(not v)
        if isinstance(n, ast.BinOp):
            l, r = _eval(n.left), _eval(n.right)
            if isinstance(n.op, (ast.LShift, ast.RShift)) and not (0 <= r <= 256):
                raise ValueError("Độ dịch bit vượt giới hạn.")
            if isinstance(n.op, ast.Add):
                return l + r
            if isinstance(n.op, ast.Sub):
                return l - r
            if isinstance(n.op, ast.Mult):
                return l * r
            if isinstance(n.op, ast.FloorDiv):
                return 0 if r == 0 else l // r
            if isinstance(n.op, ast.Mod):
                return 0 if r == 0 else l % r
            if isinstance(n.op, ast.BitAnd):
                return l & r
            if isinstance(n.op, ast.BitOr):
                return l | r
            if isinstance(n.op, ast.BitXor):
                return l ^ r
            if isinstance(n.op, ast.LShift):
                return l << r
            if isinstance(n.op, ast.RShift):
                return l >> r
        if isinstance(n, ast.BoolOp):
            vals = [_eval(v) for v in n.values]
            return int(all(vals) if isinstance(n.op, ast.And) else any(vals))
        if isinstance(n, ast.Compare):
            cur = _eval(n.left)
            for op, comp in zip(n.ops, n.comparators):
                nxt = _eval(comp)
                ok = (
                    (cur == nxt) if isinstance(op, ast.Eq) else
                    (cur != nxt) if isinstance(op, ast.NotEq) else
                    (cur < nxt) if isinstance(op, ast.Lt) else
                    (cur <= nxt) if isinstance(op, ast.LtE) else
                    (cur > nxt) if isinstance(op, ast.Gt) else
                    (cur >= nxt)
                )
                if not ok:
                    return 0
                cur = nxt
            return 1
        if isinstance(n, ast.IfExp):
            return _eval(n.body) if _eval(n.test) else _eval(n.orelse)
        if isinstance(n, ast.Call):
            fn = _SAFE_FUNCS[n.func.id]
            return int(fn(*[_eval(a) for a in n.args]))
        raise ValueError("Không tính được biểu thức oracle.")

    return int(_eval(tree))


def reconcile_combinational_oracle(c: dict, request_text: str = "") -> bool:
    """Recompute combinational case outputs deterministically using an explicit or inferred safe oracle,
    eliminating small-LLM binary counting / arithmetic hallucinations in testbench vectors.
    """
    if not isinstance(c, dict) or c.get("clock") is not None:
        return False
    inputs = c.get("inputs") or {}
    outputs = c.get("outputs") or {}
    cases = c.get("cases")
    if not isinstance(inputs, dict) or not isinstance(outputs, dict) or not isinstance(cases, list) or not cases:
        return False

    oracle = c.get("oracle")
    # Infer deterministic oracle for canonical combinational patterns when LLM omitted or miswrote `oracle`
    norm_text = remove_vietnamese_accents(f"{request_text} {c.get('behavior', '')}").lower()
    if not isinstance(oracle, dict) and len(outputs) == 1:
        out_name, out_w = next(iter(outputs.items()))
        max_out = (1 << out_w) - 1
        if len(inputs) == 1:
            in_name = next(iter(inputs))
            if re.search(r"dem so (?:luong )?bit 1|popcount|population count|count.*ones", norm_text):
                oracle = {out_name: f"bit_count({in_name})"}
            elif re.search(r"nhi phan sang gray|binary to gray", norm_text):
                oracle = {out_name: f"gray({in_name})"}
        elif len(inputs) == 2:
            p1, p2 = list(inputs.keys())
            if re.search(r"cong bao hoa|saturating add|\ba\s*\+\s*b\b.*bao hoa", norm_text):
                oracle = {out_name: f"min({max_out}, {p1} + {p2})"}
            elif re.search(r"tru bao hoa|saturating sub|chan duoi o 0", norm_text):
                oracle = {out_name: f"max(0, {p1} - {p2})"}
            elif re.search(r"hieu tuyet doi|chenh tuyet doi|absolute diff", norm_text):
                oracle = {out_name: f"abs({p1} - {p2})"}

    if not isinstance(oracle, dict) or set(oracle.keys()) != set(outputs.keys()):
        return False

    # Verify every expression parses cleanly over input names
    sample_env = {k: 0 for k in inputs}
    try:
        for out_k, expr in oracle.items():
            safe_eval_expr(expr, sample_env)
    except Exception:
        return False

    # Add informative boundary vectors (all-0, all-1, alternating 0x55/0xAA) if single-input combinational
    if len(inputs) == 1:
        in_name, w = next(iter(inputs.items()))
        mask = (1 << w) - 1
        seen_ins = {case.get("in", {}).get(in_name) for case in cases if isinstance(case, dict)}
        for extra in (0, 1, mask, mask & 0x55555555, mask & 0xAAAAAAAA):
            if 0 <= extra <= mask and extra not in seen_ins and len(cases) < 20:
                cases.append({"in": {in_name: extra}, "out": {k: 0 for k in outputs}})
                seen_ins.add(extra)

    changed = False
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("in"), dict):
            continue
        env = {k: int(case["in"][k]) for k in inputs if k in case["in"]}
        if len(env) != len(inputs):
            continue
        new_out = {}
        for out_k, expr in oracle.items():
            ow = outputs[out_k]
            val = safe_eval_expr(expr, env) & ((1 << ow) - 1)
            new_out[out_k] = val
        if case.get("out") != new_out:
            case["out"] = new_out
            changed = True
    c["oracle"] = oracle
    return changed


def reconcile_sequential_oracle(c: dict, request_text: str = "") -> bool:
    """Deterministically synthesize or repair sequential/FSM test vectors when a small LLM
    produces degenerate (all-zero) or miscounted state transitions.
    """
    if not isinstance(c, dict) or not isinstance(c.get("clock"), dict):
        return False
    inputs = c.get("inputs") or {}
    outputs = c.get("outputs") or {}
    clk_name = c["clock"].get("name")
    rst_name = c.get("synchronous_reset")
    cases = c.get("cases")
    if not isinstance(inputs, dict) or not isinstance(outputs, dict) or not clk_name:
        return False

    raw_text = f"{request_text}\n{c.get('behavior', '')}"
    norm_text = remove_vietnamese_accents(raw_text).lower()
    drives = [k for k in inputs if k != clk_name]

    # Check if existing cases are degenerate (every output stays 0 across all steps)
    all_zero_outputs = (
        isinstance(cases, list)
        and len(cases) >= 2
        and all(
            isinstance(cs, dict)
            and isinstance(cs.get("out"), dict)
            and all(v == 0 for v in cs["out"].values())
            for cs in cases
        )
    )

    # 1. Vending Machine FSM pattern (2-bit coin input + dispense [& optional change] outputs)
    coin_ports = [p for p in drives if p != rst_name and inputs.get(p) == 2]
    disp_ports = [p for p in outputs if re.search(r"dispense|nha|out|ban|hang|nuoc", p, re.I)]
    chg_ports = [p for p in outputs if re.search(r"change|thoi|du|refund", p, re.I)]
    if (
        rst_name
        and len(coin_ports) == 1
        and disp_ports
        and re.search(r"ban hang|ban nuoc|vending|lon nuoc|thoi tien|menh gia|\bcoin\b", norm_text)
    ):
        coin_p = coin_ports[0]
        disp_p = disp_ports[0]
        chg_p = chg_ports[0] if chg_ports else None

        # Extract coin denominations (default 5, 10) and price (default v1 + v2)
        m_v1 = re.search(r"01\s*[:=-]\s*(?:bo\s*|nhan\s*)?(\d+)", norm_text)
        m_v2 = re.search(r"10\s*[:=-]\s*(?:bo\s*|nhan\s*)?(\d+)", norm_text)
        m_price = (
            re.search(r"gia\b[^.;,\n]{0,30}?(?:la|=|:)\s*(\d+)", norm_text)
            or re.search(r"dat\s+(\d+)\s*k?\s+thi\s+(?:bat\s+)?dispense", norm_text)
            or re.search(r"gia\s+(\d+)\s*(?:k|dong|xu)\b", norm_text)
        )
        v1 = max(1, int(m_v1.group(1)) if m_v1 else 5)
        v2 = max(1, int(m_v2.group(1)) if m_v2 else 10)
        price = max(1, int(m_price.group(1)) if m_price else (v1 + v2))

        # Dynamically construct a chronological stimulus guaranteed to exercise:
        # 1) sync reset, 2) exact/threshold dispense, 3) idle hold, 4) overpayment change (if possible), 5) reset priority
        stim = [(1, 0)]
        # Sequence A: reach >= price using v1 followed by v2s
        cur_s = v1
        stim.append((0, 1))
        while cur_s < price and len(stim) < 10:
            cur_s += v2
            stim.append((0, 2))
        stim.append((0, 0))  # idle cycle after dispense
        # Sequence B: reach overpayment (> price) by approaching price with v1s/v2s then inserting max(v1, v2)
        big_c = 2 if v2 >= v1 else 1
        big_v = max(v1, v2)
        small_c = 1 if v1 <= v2 else 2
        small_v = min(v1, v2)
        cur_s = 0
        while cur_s + big_v <= price and len(stim) < 18:
            step_c = small_c if (cur_s + small_v < price and (cur_s + small_v + big_v) > price) else big_c
            cur_s += small_v if step_c == small_c else big_v
            stim.append((0, step_c))
            if cur_s >= price:
                cur_s = 0
                break
        if cur_s < price and len(stim) < 19:
            stim.append((0, big_c))  # triggers tot = cur_s + big_v > price when possible
        stim.extend([(0, small_c), (0, 0), (1, big_c)])  # partial accumulate -> hold -> sync reset priority
        acc = 0
        prev_disp, prev_chg = 0, 0
        rebuilt = []
        for idx, (r_val, c_val) in enumerate(stim):
            in_map = {p: 0 for p in drives}
            in_map[rst_name] = r_val
            in_map[coin_p] = c_val
            if r_val == 1:
                acc = 0
                d_val, ch_val = 0, 0
            else:
                add = v1 if c_val == 1 else (v2 if c_val == 2 else 0)
                tot = acc + add
                if tot >= price:
                    d_val = 1
                    ch_val = 1 if tot > price else 0
                    acc = 0
                else:
                    d_val = 0
                    ch_val = 0
                    acc = tot
            out_map = {k: 0 for k in outputs}
            out_map[disp_p] = d_val
            if chg_p:
                out_map[chg_p] = ch_val
            step_obj = {"in": in_map, "out": out_map}
            if idx == 3:
                # Verify synchronous output holds until active edge
                bef = {disp_p: prev_disp}
                if chg_p:
                    bef[chg_p] = prev_chg
                step_obj["before"] = bef
            prev_disp, prev_chg = d_val, ch_val
            rebuilt.append(step_obj)

        c["cases"] = rebuilt
        chg_rule = f", {chg_p}=1 nếu tổng mới > {price} (ngược lại {chg_p}=0)" if chg_p else ""
        c["behavior"] = (
            f"FSM đồng bộ tại cạnh lên {clk_name}: nếu {rst_name}=1 thì tích lũy=0, {disp_p}=0"
            + (f", {chg_p}=0" if chg_p else "")
            + f". Khi {rst_name}=0, cộng mệnh giá {coin_p} (00->0, 01->{v1}, 10->{v2}, 11->0) vào tích lũy: "
            f"nếu tổng mới >= {price} thì chốt thanh ghi {disp_p}=1{chg_rule} và đưa tích lũy về 0; "
            f"nếu tổng mới < {price} thì lưu tích lũy = tổng mới và chốt {disp_p}=0"
            + (f", {chg_p}=0." if chg_p else ".")
        )
        return True

    # 2. Sequence Detector Moore FSM pattern when cases are degenerate
    pat_m = re.search(r"chuoi(?:\s+bit)?(?:\s+noi tiep)?\s+([01]{3,8})|sequence\s+([01]{3,8})", norm_text)
    din_ports = [p for p in drives if p != rst_name and inputs.get(p) == 1]
    if all_zero_outputs and rst_name and pat_m and len(din_ports) == 1 and len(outputs) == 1:
        bits = pat_m.group(1) or pat_m.group(2)
        din_p = din_ports[0]
        out_p = next(iter(outputs))
        stream = [int(ch) for ch in (bits + bits[-2:] + "0" + bits)]
        rebuilt = [{"in": {rst_name: 1, din_p: 0}, "out": {out_p: 0}}]
        hist = ""
        for b in stream[:18]:
            hist += str(b)
            exp = int(hist.endswith(bits))
            rebuilt.append({"in": {rst_name: 0, din_p: b}, "out": {out_p: exp}})
        c["cases"] = rebuilt
        return True

    # 3. Asynchronous-reset binary counter with optional enable (prevents off-by-one case tables)
    async_rst = c.get("asynchronous_reset")
    if (
        isinstance(async_rst, dict)
        and async_rst.get("name") in drives
        and len(outputs) == 1
        and re.search(r"\b(?:bo dem|mach dem|dem|counter)\b", norm_text)
        and not re.search(r"\b(?:len xuong|up down|gray|bcd|mod)\b", norm_text)
    ):
        ar_name = async_rst["name"]
        ar_active = 0 if async_rst.get("edge") == "negedge" else 1
        ar_idle = 1 - ar_active
        other_in = [p for p in drives if p != ar_name]
        if len(other_in) <= 1:
            en_p = other_in[0] if other_in else None
            out_p, out_w = next(iter(outputs.items()))
            mask = (1 << out_w) - 1
            seq_steps = [
                (ar_active, 0),
                (ar_idle, 0),
                (ar_idle, 1),
                (ar_idle, 1),
                (ar_idle, 0),
                (ar_idle, 1),
                (ar_active, 1),
            ]
            cnt_v = 0
            rebuilt = []
            for r_v, e_v in seq_steps:
                in_d = {ar_name: r_v}
                if en_p:
                    in_d[en_p] = e_v
                if r_v == ar_active:
                    cnt_v = 0
                elif (en_p is None) or e_v == 1:
                    cnt_v = (cnt_v + 1) & mask
                rebuilt.append({"in": in_d, "out": {out_p: cnt_v}})
            c["cases"] = rebuilt
            return True

    return False


def record_sync_reset(c, request):
    """Recognize an explicit sync or async reset even when the planner omits the optional field."""
    text = remove_vietnamese_accents(request).lower()
    if not c.get("clock"):
        return
    signals = [p for p in c["inputs"] if re.fullmatch(r"(?:a?rst|reset)(?:_?[nlb])?", p, re.I)]
    if len(signals) != 1 or c["inputs"][signals[0]] != 1:
        return
    sig = signals[0]
    if re.search(r"asynchronous|bat dong bo|khong dong bo|async reset", text):
        if not c.get("asynchronous_reset") and not c.get("synchronous_reset"):
            active_low = bool(
                re.search(r"tich cuc (?:muc )?thap|active[- ]low|_n\b|_b\b", text)
                or sig.lower().endswith(("_n", "n"))
            )
            c["asynchronous_reset"] = {"name": sig, "edge": "negedge" if active_low else "posedge"}
        return
    if re.search(r"(?:reset|rst)\s+dong bo|synchronous reset|sync reset", text):
        c["synchronous_reset"] = sig


def validate_contract(c, external_bench=False):
    if not isinstance(c, dict):
        raise ValueError("Đặc tả JSON phải là object.")
    identifier(c.get("top"))
    if not isinstance(c.get("behavior"), str) or not c["behavior"].strip():
        raise ValueError("Thiếu mô tả hành vi.")
    for group in ("inputs", "outputs"):
        ports = c.get(group)
        if not isinstance(ports, dict) or not 1 <= len(ports) <= 64:
            raise ValueError("Cần khai báo cổng đầu vào và đầu ra.")
        for name, width in ports.items():
            identifier(name)
            if type(width) is not int or not 1 <= width <= 256:
                raise ValueError(f"Độ rộng không hợp lệ: {name}")
    if c["inputs"].keys() & c["outputs"].keys():
        raise ValueError("Tên cổng bị trùng.")
    drives = dict(c["inputs"])
    clk = c.get("clock")
    if clk is not None:
        if not isinstance(clk, dict) or not isinstance(clk.get("name"), str) or drives.pop(clk["name"], 0) != 1:
            raise ValueError("Clock phải là một cổng vào 1 bit.")
        if clk.get("edge") not in ("posedge", "negedge"):
            raise ValueError("Cần chọn cạnh lên hoặc cạnh xuống.")
        freq = clk.get("mhz")
        if freq is not None and (type(freq) not in (int, float) or not 0 < freq <= 10000 or not math.isfinite(freq)):
            raise ValueError("Tần số clock không hợp lệ.")
    cases = c.get("cases")
    reset = c.get("synchronous_reset")
    if reset is not None and (not clk or not isinstance(reset, str) or drives.get(reset) != 1):
        raise ValueError("synchronous_reset phải là tên một input reset 1 bit, khác clock.")
    async_rst = c.get("asynchronous_reset")
    if async_rst is not None:
        if (
            not clk
            or reset is not None
            or not isinstance(async_rst, dict)
            or not isinstance(async_rst.get("name"), str)
            or drives.get(async_rst["name"]) != 1
            or async_rst.get("edge") not in ("posedge", "negedge")
        ):
            raise ValueError("asynchronous_reset phải là {name, edge} của một input reset 1 bit, không trùng sync reset.")
    if external_bench and cases == []:
        return c
    if not isinstance(cases, list) or not 2 <= len(cases) <= 128:
        raise ValueError("Cần từ 2 tới 128 bước kiểm thử.")
    for i, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            raise ValueError(f"Case {i} không hợp lệ.")
        if i == 1 and clk and case.get("before") and not async_rst:
            raise ValueError("Outputs are unknown before the first clock edge. First reset with ONLY in and out.")
        for key, ports in (("in", drives), ("out", c["outputs"]), ("before", c["outputs"])):
            if key == "before" and key not in case:
                continue
            values = case.get(key)
            if not isinstance(values, dict) or (key != "before" and values.keys() != ports.keys()):
                raise ValueError(f"Case {i}: {key} must contain exactly these port names: {list(ports)}.")
            for n, v in values.items():
                if n not in ports or type(v) is not int or not 0 <= v < 1 << ports[n]:
                    raise ValueError(f"Case {i}: giá trị không phù hợp cho {n}.")
        if i >= 2 and clk and not async_rst and "before" in case:
            prev_out = cases[i - 2]["out"]
            for n, bval in case["before"].items():
                if bval != prev_out[n] and case["in"] == cases[i - 2]["in"]:
                    raise ValueError(
                        f"Case {i}: before[{n}]={bval} mâu thuẫn với out[{n}]={prev_out[n]} của chu kỳ {i-1}. "
                        "Tất cả cases là MỘT chuỗi mô phỏng liên tục theo thời gian."
                    )
                if bval != prev_out[n] and reset and case["in"].get(reset) == 0:
                    raise ValueError(
                        f"Case {i}: before[{n}]={bval} nhảy cóc từ out[{n}]={prev_out[n]} của chu kỳ {i-1}. "
                        "Cases là chuỗi mô phỏng liên tục từ lúc bật nguồn, không viết quy tắc rời rạc; hãy đếm tuần tự tới biên."
                    )
    if (
        not external_bench
        and len(cases) >= 4
        and not re.search(r"\bzero\b|luon bang 0|hang so 0|constant 0", remove_vietnamese_accents(c["behavior"]).lower())
        and all(all(v == 0 for v in cs["out"].values()) for cs in cases)
    ):
        raise ValueError(
            "Tất cả ngõ ra trong mọi bước kiểm thử đều bằng 0 (testbench suy biến). "
            "Hãy tạo chuỗi đầu vào để ngõ ra thay đổi sang giá trị khác 0 theo đúng yêu cầu."
        )
    return c


def render_testbench(c):
    validate_contract(c)
    top, clk = c["top"], c.get("clock")
    # Separate bench signal names from DUT names, including DUT ports named "dut".
    lines = ["\x60timescale 1ns/1ps", f"module tb_{top};"]
    for group, kind in (("inputs", "reg"), ("outputs", "wire")):
        for n, width in c[group].items():
            lines.append(f"  {kind} [{width-1}:0] sig_{n};")
    ports = list(c["inputs"]) + list(c["outputs"])
    reset = c.get("synchronous_reset")
    if reset:
        for n, width in c["outputs"].items():
            lines.append(f"  reg [{width-1}:0] saved_{n};")
    lines.append(f"  {top} dut(" + ", ".join(f".{n}(sig_{n})" for n in ports) + ");")
    lines.append("  initial begin")
    lines.append(f'    $dumpfile("{top}.vcd");')
    lines.append(f"    $dumpvars(0, tb_{top});")
    if clk:
        idle = int(clk["edge"] == "negedge")
        signal = "sig_" + clk["name"]
        lines.append(f"    {signal} = {idle};")

    def check(values, index, phase):
        for n, v in values.items():
            lit = f"{c['outputs'][n]}'d{v}"
            lines.extend([
                f"    if (sig_{n} !== {lit}) begin",
                f'      $display("SPEC2RTL_FAIL case={index} {phase} {n} expected=%0d actual=%0d", {lit}, sig_{n});',
                "      $finish;",
                "    end",
            ])

    for i, case in enumerate(c["cases"], 1):
        for n, v in case["in"].items():
            lines.append(f"    sig_{n} = {c['inputs'][n]}'d{v};")
        lines.append("    #2;")
        check(case.get("before", {}), i, "before")
        if clk:
            lines.extend([f"    {signal} = {1-idle};", "    #2;"])
        check(case["out"], i, "after")
        if clk:
            lines.extend([f"    {signal} = {idle};", "    #2;"])
        if reset:
            # A pulse entirely between active clock edges must not change stored state.
            for n in c["outputs"]:
                lines.append(f"    saved_{n} = sig_{n};")
            lines.extend([
                f"    sig_{reset} = ~sig_{reset}; #1;",
                f"    sig_{reset} = ~sig_{reset}; #1;",
            ])
            for n in c["outputs"]:
                lines.extend([
                    f"    if (sig_{n} !== saved_{n}) begin",
                    f'      $display("SPEC2RTL_FAIL case={i} synchronous reset between edges changed {n}: expected=%0d actual=%0d", saved_{n}, sig_{n});',
                    "      $finish;",
                    "    end",
                ])
    lines.extend(['    $display("SPEC2RTL_PASS");', "    $finish;", "  end", "endmodule"])
    return "\n".join(lines) + "\n"
