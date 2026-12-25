"""General Sandboxed Python Golden Reference & Self-Checking Handshake Testbench Oracle.

Provides Tier 2A (cycle-exact combinational/sequential `python_ref` -> `contract_vectors`)
and Tier 2B (variable-latency `start`/`done` protocol `python_ref` -> `python_handshake_tb`)
verification without ever calling Python `exec()` or `eval()`.
"""
from __future__ import annotations

import ast
import json
import random
import re
from typing import Any

from design_contract import validate_contract
from spec_analyzer import remove_vietnamese_accents

MAX_CODE_LEN = 6000
MAX_STEPS = 50_000
MAX_SHIFT = 256
MAX_RANGE = 512
MAX_SEQ_LEN = 1024
MAX_POW_EXP = 32
MAX_POW_BASE = 1024
MAX_CALL_DEPTH = 16
STRESS_ROWS = 24

_ALLOWED_ATTRS = frozenset({
    "get",
    "append",
    "pop",
    "keys",
    "values",
    "items",
    "copy",
    "bit_count",
    "bit_length",
})


def _gray_to_bin(val: int) -> int:
    v = max(0, int(val))
    res = 0
    while v:
        res ^= v
        v >>= 1
    return res


def _rotl(val: int, sh: int, width: int) -> int:
    w = max(1, int(width))
    m = (1 << w) - 1
    s = int(sh) % w
    v = int(val) & m
    return (((v << s) & m) | (v >> (w - s))) & m


def _rotr(val: int, sh: int, width: int) -> int:
    w = max(1, int(width))
    m = (1 << w) - 1
    s = int(sh) % w
    v = int(val) & m
    return ((v >> s) | ((v << (w - s)) & m)) & m


def _safe_range(*args: int):
    if len(args) not in (1, 2, 3):
        raise ValueError("range() nhận 1 đến 3 tham số nguyên.")
    r = range(*[int(a) for a in args])
    if len(r) > MAX_RANGE:
        raise ValueError(f"range() vượt giới hạn tối đa ({MAX_RANGE} phần tử).")
    return r


def _bit_mask(width: int) -> int:
    w = int(width)
    if not 0 <= w <= MAX_SHIFT:
        raise ValueError(f"Độ rộng mask vượt giới hạn (0..{MAX_SHIFT}).")
    return (1 << w) - 1


_SAFE_BUILTINS: dict[str, Any] = {
    "min": min,
    "max": max,
    "abs": abs,
    "int": int,
    "bool": bool,
    "len": len,
    "range": _safe_range,
    "sum": sum,
    "all": all,
    "any": any,
    "enumerate": enumerate,
    "zip": zip,
    "list": list,
    "dict": dict,
    "tuple": tuple,
    "set": set,
    "sorted": sorted,
    "bit_count": lambda x: int(x).bit_count(),
    "popcount": lambda x: int(x).bit_count(),
    "gray": lambda x: int(x) ^ (int(x) >> 1),
    "gray_to_bin": _gray_to_bin,
    "mask": _bit_mask,
    "rotl": _rotl,
    "rotr": _rotr,
    "True": True,
    "False": False,
    "None": None,
}

_FORBIDDEN_AST = tuple(
    cls
    for name in (
        "Import",
        "ImportFrom",
        "ClassDef",
        "Lambda",
        "With",
        "AsyncWith",
        "Try",
        "TryStar",
        "ExceptHandler",
        "Raise",
        "Assert",
        "Global",
        "Nonlocal",
        "Delete",
        "Yield",
        "YieldFrom",
        "Await",
        "AsyncFunctionDef",
        "AsyncFor",
        "JoinedStr",
        "FormattedValue",
        "GeneratorExp",
        "DictComp",
        "SetComp",
        "Match",
        "Starred",
        "NamedExpr",
    )
    if (cls := getattr(ast, name, None)) is not None
)


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


class _ReturnSignal(Exception):
    def __init__(self, value: Any):
        self.value = value


def _deep_copy_safe(obj: Any, depth: int = 0) -> Any:
    if depth > 16:
        raise ValueError("Cấu trúc dữ liệu trong python_ref lồng quá sâu.")
    if isinstance(obj, (int, bool, str)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {_deep_copy_safe(k, depth + 1): _deep_copy_safe(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_deep_copy_safe(x, depth + 1) for x in obj]
    if isinstance(obj, tuple):
        return tuple(_deep_copy_safe(x, depth + 1) for x in obj)
    if isinstance(obj, set):
        return {_deep_copy_safe(x, depth + 1) for x in obj}
    raise ValueError(f"Kiểu dữ liệu không được phép trong python_ref: {type(obj).__name__}")


def _validate_ast(tree: ast.Module) -> None:
    func_count = 0
    for node in ast.walk(tree):
        if isinstance(node, _FORBIDDEN_AST):
            raise ValueError(f"Lệnh không được phép trong python_ref: {type(node).__name__}")
        if isinstance(node, ast.FunctionDef):
            func_count += 1
            if func_count > 6:
                raise ValueError("Quá nhiều hàm trong python_ref (tối đa 6).")
            if node.args.vararg or node.args.kwarg or node.args.kwonlyargs or node.decorator_list:
                raise ValueError("Không hỗ trợ *args/**kwargs hoặc decorator trong python_ref.")
        elif isinstance(node, ast.Div):
            raise ValueError("Dùng phép chia nguyên '//' thay cho '/' trong python_ref.")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr not in _ALLOWED_ATTRS:
                raise ValueError(f"Thuộc tính không được phép trong python_ref: '.{node.attr}'")
        elif isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise ValueError(f"Tên định danh bắt đầu bằng '_' không được phép: {node.id}")
        elif isinstance(node, ast.Constant):
            if node.value is not None and not isinstance(node.value, (int, bool, str)):
                raise ValueError(f"Hằng số không được phép trong python_ref: {type(node.value).__name__}")
        elif isinstance(node, ast.Call):
            if node.keywords:
                raise ValueError("Không hỗ trợ keyword arguments trong lời gọi hàm python_ref.")


class _SafeFunction:
    def __init__(self, node: ast.FunctionDef, vm: "_SafeRefVM"):
        self.node = node
        self.vm = vm

    def __call__(self, *args: Any) -> Any:
        return self.vm._call_func(self.node, args)


class _SafeRefVM:
    """Pure AST tree-walk interpreter enforcing strict step, shift, power, and memory bounds."""

    def __init__(self, code: str):
        if not isinstance(code, str) or not code.strip():
            raise ValueError("Thiếu mã python_ref.")
        if len(code) > MAX_CODE_LEN:
            raise ValueError(f"Mã python_ref quá dài (>{MAX_CODE_LEN} ký tự).")
        try:
            self.tree = ast.parse(code, mode="exec")
        except SyntaxError as exc:
            raise ValueError(f"Lỗi cú pháp python_ref dòng {exc.lineno}: {exc.msg}") from exc
        _validate_ast(self.tree)

        self.steps = 0
        self.depth = 0
        self.globals: dict[str, Any] = {}
        self.functions: dict[str, _SafeFunction] = {}

        for stmt in self.tree.body:
            if isinstance(stmt, ast.FunctionDef):
                fn = _SafeFunction(stmt, self)
                self.functions[stmt.name] = fn
                self.globals[stmt.name] = fn
            elif isinstance(stmt, ast.Assign):
                val = self._eval_expr(stmt.value, self.globals)
                for tgt in stmt.targets:
                    self._assign_target(self.globals, tgt, val)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                continue
            else:
                raise ValueError(f"Cấu trúc top-level không được phép trong python_ref: {type(stmt).__name__}")

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise ValueError(f"python_ref vượt giới hạn bước thực thi ({MAX_STEPS}).")

    def call(self, name: str, *args: Any) -> Any:
        fn = self.functions.get(name)
        if fn is None:
            raise ValueError(f"Thiếu hàm '{name}(...)' bắt buộc trong python_ref.")
        self.steps = 0
        self.depth = 0
        return fn(*args)

    def _call_func(self, fnode: ast.FunctionDef, args: tuple[Any, ...]) -> Any:
        self.depth += 1
        if self.depth > MAX_CALL_DEPTH:
            raise ValueError(f"Độ sâu đệ quy trong python_ref vượt giới hạn ({MAX_CALL_DEPTH}).")
        try:
            pos_args = fnode.args.args
            defaults = fnode.args.defaults
            min_args = len(pos_args) - len(defaults)
            if not (min_args <= len(args) <= len(pos_args)):
                raise ValueError(f"Hàm {fnode.name} nhận sai số lượng tham số ({len(args)}).")
            local_env: dict[str, Any] = {}
            for idx, arg_def in enumerate(pos_args):
                if idx < len(args):
                    local_env[arg_def.arg] = args[idx]
                else:
                    def_idx = idx - min_args
                    local_env[arg_def.arg] = self._eval_expr(defaults[def_idx], local_env)
            try:
                self._exec_block(fnode.body, local_env)
            except _ReturnSignal as ret:
                return ret.value
            return None
        finally:
            self.depth -= 1

    def _exec_block(self, stmts: list[ast.stmt], env: dict[str, Any]) -> None:
        for stmt in stmts:
            self._tick()
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Break):
                raise _BreakSignal()
            if isinstance(stmt, ast.Continue):
                raise _ContinueSignal()
            if isinstance(stmt, ast.Return):
                val = self._eval_expr(stmt.value, env) if stmt.value is not None else None
                raise _ReturnSignal(val)
            if isinstance(stmt, ast.Assign):
                val = self._eval_expr(stmt.value, env)
                for tgt in stmt.targets:
                    self._assign_target(env, tgt, val)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    val = self._eval_expr(stmt.value, env)
                    self._assign_target(env, stmt.target, val)
            elif isinstance(stmt, ast.AugAssign):
                cur = self._eval_expr(stmt.target, env)
                rhs = self._eval_expr(stmt.value, env)
                new_val = self._apply_binop(stmt.op, cur, rhs)
                self._assign_target(env, stmt.target, new_val)
            elif isinstance(stmt, ast.If):
                cond = self._eval_expr(stmt.test, env)
                self._exec_block(stmt.body if cond else stmt.orelse, env)
            elif isinstance(stmt, ast.For):
                seq = self._eval_expr(stmt.iter, env)
                items = list(seq)
                if len(items) > MAX_SEQ_LEN:
                    raise ValueError(f"Vòng lặp for vượt giới hạn phần tử ({MAX_SEQ_LEN}).")
                broke = False
                for it in items:
                    self._tick()
                    self._assign_target(env, stmt.target, it)
                    try:
                        self._exec_block(stmt.body, env)
                    except _ContinueSignal:
                        continue
                    except _BreakSignal:
                        broke = True
                        break
                if not broke and stmt.orelse:
                    self._exec_block(stmt.orelse, env)
            elif isinstance(stmt, ast.While):
                broke = False
                while self._eval_expr(stmt.test, env):
                    self._tick()
                    try:
                        self._exec_block(stmt.body, env)
                    except _ContinueSignal:
                        continue
                    except _BreakSignal:
                        broke = True
                        break
                if not broke and stmt.orelse:
                    self._exec_block(stmt.orelse, env)
            elif isinstance(stmt, ast.Expr):
                self._eval_expr(stmt.value, env)
            else:
                raise ValueError(f"Câu lệnh không được hỗ trợ trong python_ref: {type(stmt).__name__}")

    def _assign_target(self, env: dict[str, Any], target: ast.AST, value: Any) -> None:
        if isinstance(target, ast.Name):
            if target.id in _SAFE_BUILTINS or target.id in self.functions:
                raise ValueError(f"Không thể ghi đè định danh hệ thống '{target.id}'.")
            env[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            seq = list(value)
            if len(seq) != len(target.elts):
                raise ValueError("Sai số phần tử khi giải nén tuple/list.")
            for sub_t, sub_v in zip(target.elts, seq):
                self._assign_target(env, sub_t, sub_v)
        elif isinstance(target, ast.Subscript):
            container = self._eval_expr(target.value, env)
            key = self._eval_subscript_index(target.slice, env)
            container[key] = value
        else:
            raise ValueError(f"Đích gán không được hỗ trợ: {type(target).__name__}")

    def _eval_subscript_index(self, slc: ast.AST, env: dict[str, Any]) -> Any:
        if isinstance(slc, ast.Slice):
            lo = self._eval_expr(slc.lower, env) if slc.lower is not None else None
            hi = self._eval_expr(slc.upper, env) if slc.upper is not None else None
            st = self._eval_expr(slc.step, env) if slc.step is not None else None
            return slice(lo, hi, st)
        return self._eval_expr(slc, env)

    def _apply_binop(self, op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(op, ast.Add):
            if isinstance(left, (list, tuple, str)) and type(left) is type(right):
                if len(left) + len(right) > MAX_SEQ_LEN:
                    raise ValueError(f"Ghép chuỗi/mảng vượt giới hạn ({MAX_SEQ_LEN}).")
            return left + right
        if isinstance(op, ast.Sub):
            return left - right
        if isinstance(op, ast.Mult):
            if isinstance(left, (list, tuple, str)) and isinstance(right, int):
                if right < 0 or len(left) * right > MAX_SEQ_LEN:
                    raise ValueError(f"Nhân chuỗi/mảng vượt giới hạn ({MAX_SEQ_LEN}).")
            elif isinstance(right, (list, tuple, str)) and isinstance(left, int):
                if left < 0 or len(right) * left > MAX_SEQ_LEN:
                    raise ValueError(f"Nhân chuỗi/mảng vượt giới hạn ({MAX_SEQ_LEN}).")
            return left * right
        if isinstance(op, ast.FloorDiv):
            return 0 if right == 0 else left // right
        if isinstance(op, ast.Mod):
            return 0 if right == 0 else left % right
        if isinstance(op, ast.Pow):
            if not isinstance(left, int) or not isinstance(right, int):
                raise ValueError("Phép lũy thừa chỉ hỗ trợ số nguyên.")
            if not (0 <= right <= MAX_POW_EXP and abs(left) <= MAX_POW_BASE):
                raise ValueError("Phép lũy thừa vượt giới hạn an toàn.")
            return left**right
        if isinstance(op, ast.LShift):
            if not (0 <= int(right) <= MAX_SHIFT):
                raise ValueError(f"Độ dịch trái vượt giới hạn (0..{MAX_SHIFT}).")
            return int(left) << int(right)
        if isinstance(op, ast.RShift):
            if not (0 <= int(right) <= MAX_SHIFT):
                raise ValueError(f"Độ dịch phải vượt giới hạn (0..{MAX_SHIFT}).")
            return int(left) >> int(right)
        if isinstance(op, ast.BitAnd):
            return left & right
        if isinstance(op, ast.BitOr):
            return left | right
        if isinstance(op, ast.BitXor):
            return left ^ right
        raise ValueError(f"Toán tử không được phép: {type(op).__name__}")

    def _eval_expr(self, node: ast.AST, env: dict[str, Any]) -> Any:
        self._tick()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in self.globals:
                return _deep_copy_safe(self.globals[node.id]) if not isinstance(self.globals[node.id], _SafeFunction) else self.globals[node.id]
            if node.id in _SAFE_BUILTINS:
                return _SAFE_BUILTINS[node.id]
            raise ValueError(f"Biến chưa khai báo trong python_ref: '{node.id}'")
        if isinstance(node, ast.List):
            if len(node.elts) > MAX_SEQ_LEN:
                raise ValueError("List quá lớn.")
            return [self._eval_expr(e, env) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._eval_expr(e, env) for e in node.elts)
        if isinstance(node, ast.Set):
            return {self._eval_expr(e, env) for e in node.elts}
        if isinstance(node, ast.Dict):
            return {self._eval_expr(k, env): self._eval_expr(v, env) for k, v in zip(node.keys, node.values)}
        if isinstance(node, ast.ListComp):
            if len(node.generators) != 1 or node.generators[0].is_async:
                raise ValueError("ListComp chỉ hỗ trợ 1 vòng lặp đồng bộ.")
            gen = node.generators[0]
            seq = list(self._eval_expr(gen.iter, env))
            if len(seq) > MAX_SEQ_LEN:
                raise ValueError("ListComp vượt giới hạn phần tử.")
            comp_env = dict(env)
            out = []
            for item in seq:
                self._tick()
                self._assign_target(comp_env, gen.target, item)
                if all(self._eval_expr(cond, comp_env) for cond in gen.ifs):
                    out.append(self._eval_expr(node.elt, comp_env))
                    if len(out) > MAX_SEQ_LEN:
                        raise ValueError("Kết quả ListComp vượt giới hạn.")
            return out
        if isinstance(node, ast.UnaryOp):
            v = self._eval_expr(node.operand, env)
            if isinstance(node.op, ast.Invert):
                return ~int(v)
            if isinstance(node.op, ast.USub):
                return -v
            if isinstance(node.op, ast.UAdd):
                return +v
            if isinstance(node.op, ast.Not):
                return not v
            raise ValueError(f"Toán tử đơn ngôi không được phép: {type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            l = self._eval_expr(node.left, env)
            r = self._eval_expr(node.right, env)
            return self._apply_binop(node.op, l, r)
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                res = True
                for val_node in node.values:
                    res = self._eval_expr(val_node, env)
                    if not res:
                        return res
                return res
            if isinstance(node.op, ast.Or):
                res = False
                for val_node in node.values:
                    res = self._eval_expr(val_node, env)
                    if res:
                        return res
                return res
        if isinstance(node, ast.Compare):
            left = self._eval_expr(node.left, env)
            for op, comp_node in zip(node.ops, node.comparators):
                right = self._eval_expr(comp_node, env)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                elif isinstance(op, ast.GtE):
                    ok = left >= right
                elif isinstance(op, ast.In):
                    ok = left in right
                elif isinstance(op, ast.NotIn):
                    ok = left not in right
                elif isinstance(op, ast.Is):
                    ok = left is right
                elif isinstance(op, ast.IsNot):
                    ok = left is not right
                else:
                    raise ValueError(f"Phép so sánh không được phép: {type(op).__name__}")
                if not ok:
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self._eval_expr(node.body, env) if self._eval_expr(node.test, env) else self._eval_expr(node.orelse, env)
        if isinstance(node, ast.Subscript):
            obj = self._eval_expr(node.value, env)
            key = self._eval_subscript_index(node.slice, env)
            return obj[key]
        if isinstance(node, ast.Attribute):
            obj = self._eval_expr(node.value, env)
            if not isinstance(obj, (dict, list, int, bool)):
                raise ValueError(f"Không cho phép truy cập thuộc tính trên kiểu {type(obj).__name__}.")
            if node.attr not in _ALLOWED_ATTRS:
                raise ValueError(f"Thuộc tính không được phép: '.{node.attr}'")
            return getattr(obj, node.attr)
        if isinstance(node, ast.Call):
            fn = self._eval_expr(node.func, env)
            if isinstance(fn, _SafeFunction) or fn in _SAFE_BUILTINS.values() or (
                hasattr(fn, "__self__")
                and isinstance(fn.__self__, (dict, list, int, bool))
                and fn.__name__ in _ALLOWED_ATTRS
            ):
                arg_vals = [self._eval_expr(a, env) for a in node.args]
                return fn(*arg_vals)
            raise ValueError("Hàm không nằm trong whitelist an toàn của python_ref.")
        raise ValueError(f"Biểu thức không được hỗ trợ trong python_ref: {type(node).__name__}")


PYTHON_REF_PLAN = """Read the user's Vietnamese or English hardware request. Return ONE JSON object, no markdown.
If a genuinely missing or contradictory behavioral requirement affects correctness, return ONLY {"questions":["a short question in Vietnamese"]}.
Otherwise return the module interface PLUS a pure-Python golden reference function (`python_ref`) and input test vectors (`stimuli`) so Python deterministically computes all expected outputs without mental arithmetic:
{
  "top": "module_name",
  "behavior": "concise Vietnamese summary stating exact ports, reset polarity, register/pipeline latency, and protocol rules",
  "inputs": {"clk": 1, "rst": 1, "din": 4},
  "outputs": {"dout": 4},
  "clock": {"name": "clk", "edge": "posedge", "mhz": null},
  "synchronous_reset": "rst",
  "asynchronous_reset": null,
  "ref_mode": "sequential",
  "handshake": null,
  "python_ref": "def step(state, inp):\\n    q = state.get('q', 0)\\n    if inp['rst']: q = 0\\n    else: q = inp['din'] & 0xF\\n    state['q'] = q\\n    return {'dout': q}\\n",
  "stimuli": [{"rst": 1, "din": 0}, {"rst": 0, "din": 5}, {"rst": 0, "din": 10}, {"rst": 1, "din": 9}]
}
Strict rules:
1. Preserve all user-specified module/port names and integer widths verbatim. Put clock in `inputs` for sequential modules, or set `clock: null` (and resets `null`) for combinational modules.
2. Choose `ref_mode`:
   - `"combinational"` (`clock: null`): `python_ref` MUST define `def compute(inp): return {<every output port>: <int>}`. `stimuli` has 6-12 input dicts.
   - `"sequential"` (fixed 1-cycle or pipeline latency): `python_ref` MUST define `def step(state, inp): ... return {<every output port>: <int>}`. Case 1 in `stimuli` MUST assert reset (`rst=1` or active-low `rst_n=0`), then de-assert reset for 5-16 representative steps testing ALL modes/edges/boundaries. Ensure `"behavior"` matches the exact cycle latency implemented in `step(state, inp)`.
   - `"handshake"` (variable-latency or multi-cycle `start`/`done` algorithm like iterative multiplier/divider/sqrt/sorter): set `"handshake": {"start": "<start_port>", "done": "<done_port>", "max_latency": 16}`, define `def compute(inp): return {<every data output except done>: <int>}`, and list 5-8 transaction input dicts in `stimuli` (with ONLY data inputs, omitting `clk`, `rst`, `start`).
3. Inside `python_ref`: NEVER use `import`, `lambda`, `class`, or `/`. Use integer `//` and bitwise ops `& | ^ << >>` with explicit masks."""

PYTHON_REF_FOR_HEADER_PLAN = """Given the user hardware request and agreed Verilog interface below, write ONLY a JSON object containing a pure-Python golden reference (`python_ref`) and input test vectors (`stimuli`) so expected outputs are computed deterministically. Return ONE JSON object, no markdown, NEVER ask questions:
{
  "ref_mode": "combinational" | "sequential" | "handshake",
  "handshake": null | {"start": "start", "done": "done", "max_latency": 16},
  "python_ref": "pure Python defining def compute(inp) (for combinational/handshake) or def step(state, inp) (for sequential)",
  "stimuli": [{"port": 0, ...}, ...]
}
Rules:
- For `sequential`, `stimuli[0]` must assert reset (if reset exists) and follow with 5-14 cycles testing all operations/modes without including clock in `stimuli`.
- For `handshake`, `stimuli` contains 5-8 transaction dicts with ONLY data inputs (omit `clk`, `rst`, and `start`), and `compute(inp)` returns every data output (excluding `done`).
- Use NO `import`, NO `lambda`, NO `/`; use `//` for integer division and return unsigned integer values for every output port."""


def _unwrap_stim_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict) and isinstance(item.get("in"), dict) and set(item.keys()) <= {"in", "out", "before"}:
        return item["in"]
    if isinstance(item, dict):
        return item
    raise ValueError("Mỗi phần tử trong stimuli phải là JSON object.")


def _normalize_stim_row(d: dict[str, Any], port_widths: dict[str, int]) -> dict[str, int]:
    return {
        p: (int(d.get(p, 0)) & ((1 << w) - 1)) if isinstance(d.get(p, 0), (int, bool)) else 0
        for p, w in port_widths.items()
    }


def _coerce_out_dict(raw: Any, exp_ports: dict[str, int]) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError("Hàm python_ref phải trả về dict ánh xạ tên cổng ngõ ra -> số nguyên.")
    missing = [p for p in exp_ports if p not in raw]
    if missing:
        raise ValueError(f"python_ref thiếu cổng ngõ ra: {missing}")
    res: dict[str, int] = {}
    for p, width in exp_ports.items():
        val = raw[p]
        if not isinstance(val, (int, bool)):
            raise ValueError(f"Giá trị ngõ ra '{p}' từ python_ref phải là số nguyên.")
        res[p] = int(val) & ((1 << width) - 1)
    return res


def _supplement_stimuli(
    norm_stim: list[dict[str, int]],
    port_widths: dict[str, int],
    target_min: int = 6,
    target_max: int = 12,
) -> list[dict[str, int]]:
    if len(norm_stim) >= target_min or not port_widths:
        return norm_stim[:target_max]
    keys = list(port_widths.keys())
    seen = {tuple(s[k] for k in keys) for s in norm_stim}
    out = list(norm_stim)
    for s_idx in range(16):
        if len(out) >= target_min:
            break
        cand: dict[str, int] = {}
        for ki, k in enumerate(keys):
            w = port_widths[k]
            m = (1 << w) - 1
            if s_idx == 0:
                cand[k] = 0
            elif s_idx == 1:
                cand[k] = m
            elif s_idx == 2:
                cand[k] = min(1, m)
            elif s_idx == 3:
                cand[k] = (0x55555555 & m) if w > 1 else (ki & 1)
            elif s_idx == 4:
                cand[k] = (0xAAAAAAAA & m) if w > 1 else ((ki + 1) & 1)
            else:
                cand[k] = ((s_idx * (17 + 7 * ki)) + ki) & m
        tup = tuple(cand[k] for k in keys)
        if tup not in seen:
            seen.add(tup)
            out.append(cand)
    return out[:target_max]


def _check_non_degenerate(rows: list[dict[str, int]], behavior: str) -> None:
    is_const_zero = bool(
        re.search(r"\bzero\b|luon bang 0|hang so 0|constant 0", remove_vietnamese_accents(behavior or "").lower())
    )
    if not is_const_zero and rows and all(all(v == 0 for v in row.values()) for row in rows):
        raise ValueError("Mọi ngõ ra từ python_ref đều bằng 0 (bộ kích thích suy biến).")


def _finish_cases(plan: dict, run_row, base: list[dict[str, int]], rst: tuple[str, int] | None = None) -> None:
    """Fill plan["cases"] from the reference, then append seeded random rows marked "stress".

    Stress rows exercise scenarios the planner did not think of. They may hit behavior the spec leaves open
    (full FIFO, invalid BCD), so the testbench reports a mismatch there as a warning, never as a failure.
    """
    cases = [{"in": row, "out": run_row(row)} for row in base]
    _check_non_degenerate([c["out"] for c in cases], str(plan.get("behavior") or ""))
    plan["cases"] = cases
    plan["oracle_source"] = "python_ref"
    _cleanup_ref_fields(plan)
    validate_contract(plan)

    ports = plan["inputs"]
    rng = random.Random(2001)
    stress = []
    try:
        for i in range(STRESS_ROWS):
            row = {p: rng.getrandbits(ports[p]) for p in base[0]}
            if rst:
                # One reset in the middle, driven exactly like the first row, catches registers left out of the reset branch.
                row = dict(base[0]) if i == STRESS_ROWS // 2 else {**row, rst[0]: 1 - rst[1]}
            stress.append({"in": row, "out": run_row(row), "stress": True})
        validate_contract({**plan, "cases": cases + stress})
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError):
        return  # The reference only covers the planned inputs: keep the planned rows.
    plan["cases"] = cases + stress


def is_model_written(contract: dict) -> bool:
    """True when the expected outputs come from the model, so failing RTL may be right and the vectors wrong."""
    if contract.get("verification_mode") == "smoke_vectors" or contract.get("oracle_source") == "python_ref_vote":
        return False
    return bool(contract.get("oracle_source")) or not contract.get("oracle_reconciled")


def votes_needed(contract: dict) -> int:
    """Distinct failing RTLs before questioning the vectors: an executed reference earns more trust than hand-worked rows."""
    return 2 if str(contract.get("oracle_source") or "").startswith("python_ref") else 1


def second_reference(contract: dict, request: str, generate) -> dict | None:
    """Ask for an independent reference and replay the SAME planned stimuli through it.

    Returns a contract with the new expected outputs, or None when no usable reference was produced.
    """
    probe = {
        k: contract.get(k)
        for k in ("top", "behavior", "inputs", "outputs", "clock", "synchronous_reset", "asynchronous_reset")
    }
    hs = contract.get("handshake") or {}
    is_hs = contract.get("verification_mode") == "python_handshake"
    query = request + "\nAgreed interface JSON:\n" + json.dumps(probe, ensure_ascii=False)
    try:
        try:
            reply, _ = generate(query, PYTHON_REF_FOR_HEADER_PLAN, True, temperature=0.5)
        except TypeError:
            reply, _ = generate(query, PYTHON_REF_FOR_HEADER_PLAN, True)
        obj = json.loads(reply[reply.index("{") : reply.rindex("}") + 1])
        probe["python_ref"] = obj["python_ref"]
        probe["ref_mode"] = "handshake" if is_hs else ("sequential" if contract.get("clock") else "combinational")
        if is_hs:
            probe["handshake"] = {k: hs.get(k) for k in ("start", "done", "max_latency")}
        rows = hs.get("transactions") if is_hs else [c for c in contract["cases"] if not c.get("stress")]
        probe["stimuli"] = [r["in"] for r in rows]
        if not reconcile_python_ref_oracle(probe, request):
            return None
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError, OSError, RuntimeError):
        return None
    probe["oracle_reconciled"] = True
    return probe


def _cleanup_ref_fields(plan: dict, keep_handshake: bool = False) -> None:
    for key in ("python_ref", "stimuli", "ref_mode"):
        plan.pop(key, None)
    if not keep_handshake and not plan.get("handshake"):
        plan.pop("handshake", None)


def reconcile_python_ref_oracle(plan: dict, prompt_text: str = "") -> bool:
    """Safely evaluate `plan["python_ref"]` in a zero-exec AST sandbox to populate deterministic
    cycle vectors (`contract_vectors`) or variable-latency `start`/`done` transactions (`python_handshake`).
    Returns False cleanly if `python_ref` is absent. Raises ValueError on invalid `python_ref`/stimuli.
    """
    if not isinstance(plan, dict):
        return False
    python_ref = plan.get("python_ref")
    if not isinstance(python_ref, str) or not python_ref.strip():
        return False

    inputs = plan.get("inputs") or {}
    outputs = plan.get("outputs") or {}
    if not isinstance(inputs, dict) or not isinstance(outputs, dict) or not inputs or not outputs:
        raise ValueError("Thiếu inputs/outputs hợp lệ để chạy python_ref.")

    clock = plan.get("clock")
    ref_mode = str(plan.get("ref_mode") or "").strip().lower()
    if not ref_mode:
        if clock is None:
            ref_mode = "combinational"
        elif isinstance(plan.get("handshake"), dict) and plan["handshake"].get("start") and plan["handshake"].get("done"):
            ref_mode = "handshake"
        else:
            ref_mode = "sequential"

    vm = _SafeRefVM(python_ref)
    stim_raw = plan.get("stimuli")
    if stim_raw is None:
        stim_raw = []
    if not isinstance(stim_raw, list):
        raise ValueError("Trường stimuli phải là danh sách JSON.")
    behavior = str(plan.get("behavior") or "")

    if ref_mode == "combinational":
        if clock is not None:
            raise ValueError("ref_mode='combinational' yêu cầu clock=null.")
        norm_stim = [_normalize_stim_row(_unwrap_stim_dict(item), inputs) for item in stim_raw[:20]]
        norm_stim = _supplement_stimuli(norm_stim, inputs, target_min=6, target_max=20)
        if len(norm_stim) < 2:
            raise ValueError("Cần ít nhất 2 vector kiểm thử cho mạch tổ hợp.")
        _finish_cases(plan, lambda row: _coerce_out_dict(vm.call("compute", dict(row)), outputs), norm_stim)
        return True

    if not isinstance(clock, dict) or not isinstance(clock.get("name"), str) or inputs.get(clock["name"]) != 1:
        raise ValueError(f"ref_mode='{ref_mode}' yêu cầu clock 1-bit hợp lệ trong inputs.")

    clk_name = clock["name"]
    drives = {p: w for p, w in inputs.items() if p != clk_name}
    if not drives:
        raise ValueError("Cần ít nhất 1 cổng đầu vào ngoài clock.")
    sync_rst = plan.get("synchronous_reset")
    async_rst = plan.get("asynchronous_reset") if isinstance(plan.get("asynchronous_reset"), dict) else None
    rst_port = sync_rst or (async_rst.get("name") if async_rst else None)
    rst_act = 0 if (not sync_rst and async_rst and async_rst.get("edge") == "negedge") else 1
    rst_idle = 1 - rst_act

    if ref_mode == "sequential":
        norm_stim = [_normalize_stim_row(_unwrap_stim_dict(item), drives) for item in stim_raw[:64]]
        if rst_port and rst_port in drives:
            if not norm_stim or norm_stim[0].get(rst_port) != rst_act:
                rst_row = {p: 0 for p in drives}
                rst_row[rst_port] = rst_act
                norm_stim.insert(0, rst_row)
            if not any(row.get(rst_port) == rst_idle for row in norm_stim):
                raise ValueError(f"stimuli phải nhả reset ({rst_port}={rst_idle}) để mạch vận hành.")
        if len(norm_stim) < 2 or len(norm_stim) > 64:
            raise ValueError("stimuli tuần tự cần từ 2 tới 64 chu kỳ.")

        state: dict[str, Any] = {}
        _finish_cases(
            plan,
            lambda row: _coerce_out_dict(vm.call("step", state, dict(row)), outputs),
            norm_stim,
            (rst_port, rst_act) if rst_port in drives else None,
        )
        return True

    if ref_mode == "handshake":
        hs = plan.get("handshake")
        if not isinstance(hs, dict):
            raise ValueError("ref_mode='handshake' yêu cầu object handshake {start, done, max_latency}.")
        start_p = hs.get("start")
        done_p = hs.get("done")
        if not isinstance(start_p, str) or start_p not in drives or drives[start_p] != 1 or start_p == rst_port:
            raise ValueError("handshake.start phải là một cổng vào 1-bit khác clock và reset.")
        if not isinstance(done_p, str) or done_p not in outputs or outputs[done_p] != 1:
            raise ValueError("handshake.done phải là một cổng ra 1-bit trong outputs.")
        data_inputs = {p: w for p, w in drives.items() if p != rst_port and p != start_p}
        data_outputs = {p: w for p, w in outputs.items() if p != done_p}
        if not data_outputs:
            raise ValueError("Mạch handshake cần ít nhất 1 cổng ngõ ra dữ liệu ngoài cờ done.")
        try:
            max_lat = int(hs.get("max_latency") or 16)
        except (TypeError, ValueError):
            max_lat = 16
        max_lat = max(4, min(64, max_lat))

        norm_stim = [_normalize_stim_row(_unwrap_stim_dict(item), data_inputs) for item in stim_raw[:12]]
        if data_inputs:
            norm_stim = _supplement_stimuli(norm_stim, data_inputs, target_min=4, target_max=12)
        elif not norm_stim:
            norm_stim = [{} for _ in range(3)]

        transactions = []
        for tx_in in norm_stim:
            raw_out = vm.call("compute", dict(tx_in))
            exp_out = _coerce_out_dict(raw_out, data_outputs)
            transactions.append({"in": tx_in, "out": exp_out})
        _check_non_degenerate([t["out"] for t in transactions], behavior)

        plan["handshake"] = {
            "start": start_p,
            "done": done_p,
            "max_latency": max_lat,
            "transactions": transactions,
        }
        plan["cases"] = []
        plan["verification_mode"] = "python_handshake"
        plan["oracle_source"] = "python_ref_handshake"
        _cleanup_ref_fields(plan, keep_handshake=True)
        validate_contract(plan, external_bench=True)
        return True

    raise ValueError(f"ref_mode không hợp lệ: {ref_mode!r}")


def render_handshake_testbench(contract: dict) -> str:
    """Generate a strict IEEE 1364-2001 Verilog self-checking protocol testbench for `python_handshake` contracts."""
    validate_contract(contract, external_bench=True)
    hs = contract.get("handshake") or {}
    start_p = hs["start"]
    done_p = hs["done"]
    max_lat = int(hs.get("max_latency") or 16)
    transactions = hs.get("transactions") or []
    if not transactions:
        raise ValueError("Thiếu danh sách transactions trong handshake contract.")

    top = contract["top"]
    clk = contract["clock"]
    clk_name = clk["name"]
    clk_edge = clk.get("edge", "posedge")
    idle_clk = int(clk_edge == "negedge")
    act_event = f"{clk_edge} sig_{clk_name}"
    opp_edge = "posedge" if clk_edge == "negedge" else "negedge"
    opp_event = f"{opp_edge} sig_{clk_name}"

    sync_rst = contract.get("synchronous_reset")
    async_rst = contract.get("asynchronous_reset") if isinstance(contract.get("asynchronous_reset"), dict) else None
    rst_port = sync_rst or (async_rst.get("name") if async_rst else None)
    rst_active = (0 if async_rst and async_rst.get("edge") == "negedge" else 1) if rst_port else 0
    rst_idle = 1 - rst_active

    drives = [n for n in contract["inputs"] if n != clk_name]
    data_inputs = [n for n in drives if n != rst_port and n != start_p]
    data_outputs = [n for n in contract["outputs"] if n != done_p]

    lines = ["\x60timescale 1ns/1ps", f"module tb_{top};"]
    for group, kind in (("inputs", "reg"), ("outputs", "wire")):
        for n, width in contract[group].items():
            lines.append(f"  {kind} [{width - 1}:0] sig_{n};")
    if sync_rst:
        for n, width in contract["outputs"].items():
            lines.append(f"  reg [{width - 1}:0] saved_{n};")
    lines.extend([
        "  integer cyc_k;",
        "  integer seen_done;",
        "  integer lat_lo;",
        "  integer lat_hi;",
        "  integer sync_probe_done;",
    ])
    ports = list(contract["inputs"]) + list(contract["outputs"])
    lines.append(f"  {top} dut(" + ", ".join(f".{n}(sig_{n})" for n in ports) + ");")
    lines.append(f"  initial sig_{clk_name} = {idle_clk};")
    lines.append(f"  always #10 sig_{clk_name} = ~sig_{clk_name};")
    lines.extend([
        "  initial begin",
        f'    $dumpfile("{top}.vcd");',
        f"    $dumpvars(0, tb_{top});",
        "    sync_probe_done = 0;",
        "    lat_lo = 9999;",
        "    lat_hi = 0;",
        f"    sig_{start_p} = 1'b0;",
    ])
    if rst_port:
        lines.append(f"    sig_{rst_port} = 1'b{rst_active};")
    for n in data_inputs:
        lines.append(f"    sig_{n} = {contract['inputs'][n]}'d0;")

    # 1. Reset check (2 active edges)
    lines.extend([
        f"    @({act_event}); #1;",
        f"    @({act_event}); #1;",
        f"    if (^sig_{done_p} === 1'bx || sig_{done_p} !== 1'b0) begin",
        f'      $display("SPEC2RTL_FAIL reset failed: {done_p}=%b", sig_{done_p});',
        "      $finish;",
        "    end",
    ])
    for n in data_outputs:
        lines.extend([
            f"    if (^sig_{n} === 1'bx) begin",
            f'      $display("SPEC2RTL_FAIL reset left X/Z on {n}=%b", sig_{n});',
            "      $finish;",
            "    end",
        ])

    if rst_port:
        lines.extend([
            f"    @({opp_event});",
            f"    sig_{rst_port} = 1'b{rst_idle};",
        ])

    # 2. Idle stability check (3 active edges with start=0)
    lines.extend([
        "    repeat (3) begin",
        f"      @({act_event}); #1;",
        f"      if (^sig_{done_p} === 1'bx || sig_{done_p} !== 1'b0) begin",
        f'        $display("SPEC2RTL_FAIL spurious {done_p}=1 while {start_p}=0 in IDLE");',
        "        $finish;",
        "      end",
        "    end",
    ])

    def _emit_xz_check(tx_label: str) -> None:
        lines.extend([
            f"      if (^sig_{done_p} === 1'bx) begin",
            f'        $display("SPEC2RTL_FAIL tx={tx_label} cyc=%0d X/Z detected on {done_p}=%b", cyc_k, sig_{done_p});',
            "        $finish;",
            "      end",
        ])
        for out_n in data_outputs:
            lines.extend([
                f"      if (^sig_{out_n} === 1'bx) begin",
                f'        $display("SPEC2RTL_FAIL tx={tx_label} cyc=%0d X/Z detected on {out_n}=%b", cyc_k, sig_{out_n});',
                "        $finish;",
                "      end",
            ])

    def _emit_expect_check(tx_label: str, exp_map: dict[str, int]) -> None:
        for out_n in data_outputs:
            w = contract["outputs"][out_n]
            lit = f"{w}'d{exp_map[out_n]}"
            lines.extend([
                f"        if (sig_{out_n} !== {lit}) begin",
                f'          $display("SPEC2RTL_FAIL tx={tx_label} cyc=%0d {out_n} expected=%0d actual=%0d", cyc_k, {lit}, sig_{out_n});',
                "          $finish;",
                "        end",
            ])
        if sync_rst:
            lines.extend([
                "        if (!sync_probe_done) begin",
                "          sync_probe_done = 1;",
            ])
            for out_n in contract["outputs"]:
                lines.append(f"          saved_{out_n} = sig_{out_n};")
            lines.extend([
                f"          sig_{sync_rst} = ~sig_{sync_rst}; #1;",
                f"          sig_{sync_rst} = ~sig_{sync_rst}; #1;",
            ])
            for out_n in contract["outputs"]:
                lines.extend([
                    f"          if (sig_{out_n} !== saved_{out_n}) begin",
                    f'            $display("SPEC2RTL_FAIL tx={tx_label} synchronous reset between edges changed {out_n}: expected=%0d actual=%0d", saved_{out_n}, sig_{out_n});',
                    "            $finish;",
                    "          end",
                ])
            lines.append("        end")

    # 3. Handshake transactions
    for tx_idx, tx in enumerate(transactions, 1):
        tx_in = tx["in"]
        tx_out = tx["out"]
        lines.append(f"    // Transaction {tx_idx}")
        lines.append(f"    @({opp_event});")
        for n in data_inputs:
            lines.append(f"    sig_{n} = {contract['inputs'][n]}'d{tx_in[n]};")
        lines.extend([
            f"    sig_{start_p} = 1'b1;",
            "    seen_done = 0;",
            "    cyc_k = 0;",
            f"    @({act_event}); #1;",
        ])
        _emit_xz_check(str(tx_idx))
        lines.append(f"    if (sig_{done_p} === 1'b1) begin")
        lines.append("      seen_done = seen_done + 1;")
        lines.append("      lat_lo = 0;")
        _emit_expect_check(str(tx_idx), tx_out)
        lines.append("    end")
        lines.append(f"    @({opp_event});")
        lines.append(f"    sig_{start_p} = 1'b0;")
        for n in data_inputs:
            lines.append(f"    sig_{n} = {contract['inputs'][n]}'d0;")
        lines.extend([
            f"    for (cyc_k = 1; cyc_k <= {max_lat}; cyc_k = cyc_k + 1) begin",
            f"      @({act_event}); #1;",
        ])
        _emit_xz_check(str(tx_idx))
        lines.append(f"      if (sig_{done_p} === 1'b1) begin")
        lines.append("        seen_done = seen_done + 1;")
        lines.append("        if (cyc_k < lat_lo) lat_lo = cyc_k;")
        lines.append("        if (cyc_k > lat_hi) lat_hi = cyc_k;")
        _emit_expect_check(str(tx_idx), tx_out)
        lines.extend([
            "      end",
            "    end",
            "    if (seen_done !== 1) begin",
            f'      $display("SPEC2RTL_FAIL tx={tx_idx} done_pulses=%0d (expected exactly 1 pulse within {max_lat} cycles)", seen_done);',
            "      $finish;",
            "    end",
        ])

    lines.append('    $display("SPEC2RTL_LATENCY %0d %0d", lat_lo, lat_hi);')
    lines.extend(['    $display("SPEC2RTL_PASS");', "    $finish;", "  end", "endmodule"])
    return "\n".join(lines) + "\n"
