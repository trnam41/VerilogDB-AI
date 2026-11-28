"""Build verified spec/RTL pairs across combinational, sequential counter, shift-register,
PWM, edge-detector, signed arithmetic, async/sync reset, and FSM families.
Every generated pair is simulated and verified with Icarus Verilog before saving.
"""
import argparse
import json
import random
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Core 35 bit-vector / arithmetic operations (kept backward-compatible with eval_generation.py)
# Tuple: (name, Vietnamese requirement, Verilog expression, independent integer oracle)
OPS = [
    ("add", "cộng a với b", "a + b", lambda a, b, w: a + b),
    ("sub", "lấy a trừ b", "a - b", lambda a, b, w: a - b),
    ("mul", "nhân a với b", "a * b", lambda a, b, w: a * b),
    ("and", "AND từng bit", "a & b", lambda a, b, w: a & b),
    ("or", "OR từng bit", "a | b", lambda a, b, w: a | b),
    ("xor", "XOR từng bit", "a ^ b", lambda a, b, w: a ^ b),
    ("nand", "đảo kết quả AND", "~(a & b)", lambda a, b, w: ~(a & b)),
    ("nor", "đảo kết quả OR", "~(a | b)", lambda a, b, w: ~(a | b)),
    ("xnor", "so khớp từng cặp bit (XNOR)", "~(a ^ b)", lambda a, b, w: ~(a ^ b)),
    ("clear", "xóa trong a các bit được đánh dấu bởi b", "a & ~b", lambda a, b, w: a & ~b),
    ("min", "lấy giá trị nhỏ hơn giữa a và b", "a < b ? a : b", lambda a, b, w: min(a, b)),
    ("max", "lấy giá trị lớn hơn giữa a và b", "a > b ? a : b", lambda a, b, w: max(a, b)),
    ("diff", "tính độ chênh tuyệt đối", "a >= b ? a-b : b-a", lambda a, b, w: abs(a - b)),
    ("sat_sub", "trừ b khỏi a, chặn dưới ở 0", "a >= b ? a-b : 0", lambda a, b, w: max(0, a - b)),
    ("sat_add", "cộng bão hòa tại giá trị cực đại W bit", "a > ~b ? {W{1'b1}} : a+b", lambda a, b, w: min(2**w - 1, a + b)),
    ("inc", "tăng a thêm một", "a + 1'b1", lambda a, b, w: a + 1),
    ("dec", "giảm a đi một", "a - 1'b1", lambda a, b, w: a - 1),
    ("neg", "lấy bù hai của a", "-a", lambda a, b, w: -a),
    ("inv", "đảo từng bit của a", "~a", lambda a, b, w: ~a),
    ("lsl", "dịch trái a một vị trí, điền 0", "a << 1", lambda a, b, w: a * 2),
    ("lsr", "dịch phải logic a một vị trí", "a >> 1", lambda a, b, w: a // 2),
    ("rol", "quay vòng a sang trái một bit", "{a[W-2:0],a[W-1]}", lambda a, b, w: (a * 2) + (a >> (w - 1))),
    ("ror", "quay vòng a sang phải một bit", "{a[0],a[W-1:1]}", lambda a, b, w: (a // 2) + ((a % 2) << (w - 1))),
    ("gray", "đổi a từ nhị phân sang Gray", "a ^ (a >> 1)", lambda a, b, w: a ^ (a // 2)),
    ("lsb", "chỉ giữ bit 1 thấp nhất của a", "a & -a", lambda a, b, w: a & -a),
    ("drop_lsb", "xóa bit 1 thấp nhất của a", "a & (a-1'b1)", lambda a, b, w: a & (a - 1)),
    ("parity", "trả về 1 nếu số bit 1 của a là lẻ", "^a", lambda a, b, w: a.bit_count() % 2),
    ("onehot", "phát hiện a có đúng một bit 1", "(a != 0) && ((a & (a-1'b1)) == 0)", lambda a, b, w: int(a.bit_count() == 1)),
    ("carry", "trả về bit nhớ khi cộng a và b", "a > ~b", lambda a, b, w: int(a + b >= 2**w)),
    ("borrow", "trả về bit mượn khi trừ b khỏi a", "a < b", lambda a, b, w: int(a < b)),
    ("eq", "so sánh bằng, đúng trả 1", "a == b", lambda a, b, w: int(a == b)),
    ("overlap", "trả 1 khi a và b cùng bật ít nhất một vị trí", "|(a & b)", lambda a, b, w: int(bool(a & b))),
    ("subset", "trả 1 khi mọi bit 1 của a cũng bật trong b", "(a & ~b) == 0", lambda a, b, w: int(not (a & ~b))),
    ("allones", "trả 1 nếu tất cả bit của a bằng 1", "&a", lambda a, b, w: int(a == 2**w - 1)),
    ("major", "tính bit đa số của từng bộ ba gồm a, b và bit thấp nhất của a lặp trên toàn bus", "(a & b) | ((a | b) & {W{a[0]}})", lambda a, b, w: (a & b) | ((a | b) * (a % 2))),
]
MODES = ["comb", "reg", "enabled"]
WIDTHS = list(range(2, 33)) + [40, 48, 64]
HELD_OUT_WIDTHS = (7, 13, 23, 40)


def design(op, w, mode):
    name, desc, expr, _ = op
    top = f"rtl_{name}_{w}_{mode}"
    inputs = "input [W-1:0] a, b"
    prefix = "" if mode == "comb" else "input clk, rst, " + ("input en, " if mode == "enabled" else "")
    body = f"assign y = {expr};"
    behavior = "Yêu cầu mạch tổ hợp."
    if mode != "comb":
        enable = " else if (en)" if mode == "enabled" else " else"
        body = f"always @(posedge clk) begin\n  if (rst) y <= 0;{enable} y <= {expr};\nend"
        behavior = "Chốt y tại cạnh lên clk, reset đồng bộ rst=1 ưu tiên xóa y."
        if mode == "enabled":
            behavior += " Khi en=0 giữ nguyên y."
    rtl = (
        f"module {top} #(parameter W={w})({prefix}{inputs}, "
        f"output {'reg ' if mode != 'comb' else ''}[W-1:0] y);\n{body}\nendmodule"
    )
    prompt = (
        f"Viết module {top}, hai ngõ vào a, b không dấu {w} bit; {desc}. "
        f"Ngõ ra y {w} bit chứa các bit thấp của kết quả, giá trị logic được mở rộng bằng 0. {behavior}"
    )
    return {"family": name, "width": w, "mode": mode, "top": top, "prompt": prompt, "rtl": rtl}


def bench(row, oracle):
    top, w, mode = row["top"], row["width"], row["mode"]
    mask = 2**w - 1
    rng = random.Random(top)
    pairs = [(0, 0), (1, 0), (mask, 1), (mask, mask), (mask - 1, 1), (1, mask), (1 << (w - 1), 2)]
    pairs += [(rng.getrandbits(w), rng.getrandbits(w)) for _ in range(12)]
    ctrl = "" if mode == "comb" else ".clk(clk),.rst(rst)," + (".en(en)," if mode == "enabled" else "")
    lines = [
        f"module tb_{top}; reg [{w-1}:0] a,b; wire [{w-1}:0] y; reg clk,rst,en;",
        f"{top} dut({ctrl}.a(a),.b(b),.y(y)); initial begin clk=0;",
    ]
    last = 0
    for i, (a, b) in enumerate(pairs):
        rst = int(i in (0, 12))
        en = int(i not in (3, 8, 12))
        lines.append(f"a={w}'h{a:x}; b={w}'h{b:x}; rst={rst}; en={en}; #1;")
        if mode != "comb":
            if i:
                lines.append(f'if (y !== {w}\'h{last:x}) $display("FAIL {top} pre {i}");')
            lines.append("clk=1; #1;")
        value = oracle(a, b, w) & mask
        if mode != "comb" and rst:
            value = 0
        elif mode == "enabled" and not en:
            value = last
        last = value
        lines.append(f'if (y !== {w}\'h{value:x}) $display("FAIL {top} {i}"); clk=0; #1;')
    return "\n".join(lines + [f'$display("OK {top}"); end endmodule'])


def build_extended_sequential_and_fsm_suites():
    """Generate rich, explicitly-ported sequential, counter, FSM, shift, PWM, popcount,
    and async-reset designs matching real `design.py` contracts, each paired with a self-checking TB.
    """
    suites = []
    ext_widths = [4, 5, 6, 7, 8, 10, 12, 13, 16, 20, 23, 24, 32]

    # 1. Modulo-M Counter (e.g., decimal counter 0..9, 0..5, 0..11, 0..59, etc.)
    mod_configs = [
        (4, 10), (4, 6), (4, 12), (5, 24), (6, 60), (7, 100),
        (8, 200), (10, 500), (12, 1000), (13, 5000), (16, 10000),
    ]
    for w, mod_val in mod_configs:
        max_v = mod_val - 1
        top = f"rtl_modcnt_{w}_{mod_val}"
        prompt = (
            f"Tạo module {top}, input clk, rst, en và output count {w} bit. "
            f"Tại cạnh lên clk, nếu rst=1 thì count về 0 (reset đồng bộ ưu tiên cao nhất), "
            f"nếu en=0 giữ nguyên, còn lại đếm tăng từ 0 đến {max_v} rồi quay về 0."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire en,\n"
            f"    output reg [{w-1}:0] count\n"
            f");\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst)\n"
            f"        count <= {w}'d0;\n"
            f"    else if (en) begin\n"
            f"        if (count == {w}'d{max_v})\n"
            f"            count <= {w}'d0;\n"
            f"        else\n"
            f"            count <= count + {w}'d1;\n"
            f"    end\n"
            f"end\n"
            f"endmodule"
        )
        steps = min(mod_val + 4, 24)
        tb_lines = [
            f"module tb_{top}; reg clk, rst, en; wire [{w-1}:0] count;",
            f"{top} dut(.clk(clk),.rst(rst),.en(en),.count(count));",
            "initial begin clk=0; rst=1; en=1; #1; clk=1; #1; clk=0; #1;",
            f'if (count !== {w}\'d0) $display("FAIL {top} rst");',
        ]
        cur = 0
        for s in range(steps):
            en_v = 0 if s == 2 else 1
            rst_v = 1 if s == steps - 1 else 0
            tb_lines.append(f"rst={rst_v}; en={en_v}; #1; clk=1; #1; clk=0; #1;")
            if rst_v:
                cur = 0
            elif en_v:
                cur = 0 if cur == max_v else cur + 1
            tb_lines.append(f'if (count !== {w}\'d{cur}) $display("FAIL {top} step_{s}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "mod_cnt", "width": w, "mode": "enabled", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 2. Up/Down Counter with sync reset & enable
    for w in ext_widths:
        top = f"rtl_updown_{w}_enabled"
        mask = (1 << w) - 1
        prompt = (
            f"Thiết kế bộ đếm lên xuống {top} độ rộng {w} bit. Ngõ vào clk, rst đồng bộ mức cao, en, up; "
            f"ngõ ra q {w} bit. Tại cạnh lên clk: rst=1 xóa q về 0; en=0 giữ q; en=1 thì đếm tăng khi up=1 và đếm giảm khi up=0."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire en,\n"
            f"    input wire up,\n"
            f"    output reg [{w-1}:0] q\n"
            f");\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst)\n"
            f"        q <= {w}'d0;\n"
            f"    else if (en) begin\n"
            f"        if (up)\n"
            f"            q <= q + {w}'d1;\n"
            f"        else\n"
            f"            q <= q - {w}'d1;\n"
            f"    end\n"
            f"end\n"
            f"endmodule"
        )
        seq = [(1, 1, 1), (0, 1, 1), (0, 1, 1), (0, 0, 1), (0, 1, 0), (0, 1, 0), (0, 1, 0), (1, 1, 0)]
        tb_lines = [
            f"module tb_{top}; reg clk, rst, en, up; wire [{w-1}:0] q;",
            f"{top} dut(.clk(clk),.rst(rst),.en(en),.up(up),.q(q)); initial begin clk=0;",
        ]
        cur = 0
        for idx, (r_v, e_v, u_v) in enumerate(seq):
            tb_lines.append(f"rst={r_v}; en={e_v}; up={u_v}; #1; clk=1; #1; clk=0; #1;")
            if r_v:
                cur = 0
            elif e_v:
                cur = ((cur + 1) if u_v else (cur - 1)) & mask
            tb_lines.append(f'if (q !== {w}\'d{cur}) $display("FAIL {top} {idx}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "updown_cnt", "width": w, "mode": "enabled", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 3. Serial Bit-1 Accumulator Counter (dem_bit_1 pattern)
    for w in ext_widths:
        top = f"rtl_serial_bit1_{w}_reg"
        mask = (1 << w) - 1
        prompt = (
            f"Tạo module {top}. Mỗi cạnh lên clk nhận một bit din. Reset rst đồng bộ tích cực cao ưu tiên đưa count về 0. "
            f"Nếu din=1 tăng count, nếu din=0 giữ nguyên. Output count {w} bit không dấu."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire din,\n"
            f"    output reg [{w-1}:0] count\n"
            f");\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst)\n"
            f"        count <= {w}'d0;\n"
            f"    else if (din)\n"
            f"        count <= count + {w}'d1;\n"
            f"end\n"
            f"endmodule"
        )
        bits = [(1, 1), (0, 1), (0, 0), (0, 1), (0, 1), (0, 0), (1, 1), (0, 1)]
        tb_lines = [
            f"module tb_{top}; reg clk, rst, din; wire [{w-1}:0] count;",
            f"{top} dut(.clk(clk),.rst(rst),.din(din),.count(count)); initial begin clk=0;",
        ]
        cur = 0
        for idx, (r_v, d_v) in enumerate(bits):
            tb_lines.append(f"rst={r_v}; din={d_v}; #1; clk=1; #1; clk=0; #1;")
            cur = 0 if r_v else ((cur + d_v) & mask)
            tb_lines.append(f'if (count !== {w}\'d{cur}) $display("FAIL {top} {idx}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "serial_bit1", "width": w, "mode": "reg", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 4. Parallel Combinational Popcount (count 1s in a word)
    for w in [4, 6, 7, 8, 12, 13, 16, 23, 32]:
        out_w = (w).bit_length()
        top = f"rtl_popcount_{w}_comb"
        prompt = (
            f"Tạo mạch tổ hợp {top} đếm số bit 1 song song trong từ dữ liệu din {w} bit. "
            f"Đầu ra count {out_w} bit cập nhật ngay khi din thay đổi."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire [{w-1}:0] din,\n"
            f"    output reg [{out_w-1}:0] count\n"
            f");\n"
            f"integer i;\n"
            f"always @(*) begin\n"
            f"    count = {out_w}'d0;\n"
            f"    for (i = 0; i < {w}; i = i + 1)\n"
            f"        count = count + {{{out_w-1}'d0, din[i]}};\n"
            f"end\n"
            f"endmodule"
        )
        mask = (1 << w) - 1
        rng = random.Random(top)
        samples = [0, 1, mask, mask >> 1, (1 << (w // 2)) - 1] + [rng.getrandbits(w) for _ in range(6)]
        tb_lines = [
            f"module tb_{top}; reg [{w-1}:0] din; wire [{out_w-1}:0] count;",
            f"{top} dut(.din(din),.count(count)); initial begin",
        ]
        for idx, val in enumerate(samples):
            tb_lines.append(f"din = {w}'h{val:x}; #1;")
            tb_lines.append(f'if (count !== {out_w}\'d{val.bit_count()}) $display("FAIL {top} {idx}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "popcount", "width": w, "mode": "comb", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 5. Asynchronous Active-Low Reset Register/Counter (teaches async vs sync distinction)
    for w in ext_widths:
        top = f"rtl_async_cnt_{w}_enabled"
        mask = (1 << w) - 1
        prompt = (
            f"Thiết kế bộ đếm {w} bit {top} có reset bất đồng bộ tích cực mức thấp rst_n (asynchronous active-low reset), "
            f"xung nhịp cạnh lên clk và ngõ cho phép en. Khi rst_n=0, q về 0 ngay lập tức không chờ clk; khi cạnh lên clk mà en=1 thì q tăng 1."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst_n,\n"
            f"    input wire en,\n"
            f"    output reg [{w-1}:0] q\n"
            f");\n"
            f"always @(posedge clk or negedge rst_n) begin\n"
            f"    if (!rst_n)\n"
            f"        q <= {w}'d0;\n"
            f"    else if (en)\n"
            f"        q <= q + {w}'d1;\n"
            f"end\n"
            f"endmodule"
        )
        tb_lines = [
            f"module tb_{top}; reg clk, rst_n, en; wire [{w-1}:0] q;",
            f"{top} dut(.clk(clk),.rst_n(rst_n),.en(en),.q(q)); initial begin",
            "clk=0; rst_n=0; en=1; #1;",
            f'if (q !== {w}\'d0) $display("FAIL {top} async0");',
            "rst_n=1; #1; clk=1; #1; clk=0; #1;",
            f'if (q !== {w}\'d1) $display("FAIL {top} c1");',
            "clk=1; #1; clk=0; #1;",
            f'if (q !== {w}\'d2) $display("FAIL {top} c2");',
            "rst_n=0; #1;",  # async clear between clock edges
            f'if (q !== {w}\'d0) $display("FAIL {top} async_mid");',
            f'$display("OK {top}"); end endmodule',
        ]
        suites.append((
            {"family": "async_cnt_lo", "width": w, "mode": "enabled", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 6. SIPO Shift Register & PWM Generator
    for w in ext_widths:
        top = f"rtl_sipo_{w}_enabled"
        mask = (1 << w) - 1
        prompt = (
            f"Viết module thanh ghi dịch nối tiếp sang song song {top} rộng {w} bit. "
            f"Cổng vào clk, rst đồng bộ mức cao, en, sin; cổng ra q {w} bit. Tại cạnh lên clk: rst=1 xóa q=0; en=1 dịch trái q và đưa sin vào bit thấp nhất q[0]."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire en,\n"
            f"    input wire sin,\n"
            f"    output reg [{w-1}:0] q\n"
            f");\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst)\n"
            f"        q <= {w}'d0;\n"
            f"    else if (en)\n"
            f"        q <= {{q[{w-2}:0], sin}};\n"
            f"end\n"
            f"endmodule"
        )
        tb_lines = [
            f"module tb_{top}; reg clk, rst, en, sin; wire [{w-1}:0] q;",
            f"{top} dut(.clk(clk),.rst(rst),.en(en),.sin(sin),.q(q)); initial begin clk=0;",
        ]
        cur = 0
        for idx, (r_v, e_v, s_v) in enumerate([(1, 1, 1), (0, 1, 1), (0, 1, 0), (0, 0, 1), (0, 1, 1)]):
            tb_lines.append(f"rst={r_v}; en={e_v}; sin={s_v}; #1; clk=1; #1; clk=0; #1;")
            if r_v:
                cur = 0
            elif e_v:
                cur = ((cur << 1) | s_v) & mask
            tb_lines.append(f'if (q !== {w}\'d{cur}) $display("FAIL {top} {idx}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "sipo_reg", "width": w, "mode": "enabled", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 7. Moore Sequence Detector FSMs across binary patterns
    patterns = [
        ("101", 3, "S0: state <= din ? S1 : S0;\n            S1: state <= din ? S1 : S2;\n            S2: state <= din ? S3 : S0;\n            S3: state <= din ? S1 : S2;"),
        ("110", 3, "S0: state <= din ? S1 : S0;\n            S1: state <= din ? S2 : S0;\n            S2: state <= din ? S2 : S3;\n            S3: state <= din ? S1 : S0;"),
        ("1011", 4, "S0: state <= din ? S1 : S0;\n            S1: state <= din ? S1 : S2;\n            S2: state <= din ? S3 : S0;\n            S3: state <= din ? S4 : S2;\n            S4: state <= din ? S1 : S2;"),
        ("1001", 4, "S0: state <= din ? S1 : S0;\n            S1: state <= din ? S1 : S2;\n            S2: state <= din ? S1 : S3;\n            S3: state <= din ? S4 : S0;\n            S4: state <= din ? S1 : S2;"),
    ]
    for pat_bits, plen, transitions in patterns:
        top = f"rtl_fsm_seq_{pat_bits}"
        st_defs = ", ".join(f"S{k} = 3'd{k}" for k in range(plen + 1))
        prompt = (
            f"Thiết kế máy trạng thái FSM kiểu Moore {top} phát hiện chuỗi bit nối tiếp {pat_bits} có chồng lấp. "
            f"Ngõ vào clk, rst đồng bộ mức cao, din; ngõ ra detected bằng 1 khi nhận đủ chuỗi {pat_bits}."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire din,\n"
            f"    output wire detected\n"
            f");\n"
            f"localparam {st_defs};\n"
            f"reg [2:0] state;\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst) state <= S0;\n"
            f"    else begin\n"
            f"        case (state)\n"
            f"            {transitions}\n"
            f"            default: state <= S0;\n"
            f"        endcase\n"
            f"    end\n"
            f"end\n"
            f"assign detected = (state == S{plen});\n"
            f"endmodule"
        )
        stream = "0" + pat_bits + pat_bits[-2:] + "0" + pat_bits
        tb_lines = [
            f"module tb_{top}; reg clk, rst, din; wire detected;",
            f"{top} dut(.clk(clk),.rst(rst),.din(din),.detected(detected));",
            "initial begin clk=0; rst=1; din=0; #1; clk=1; #1; clk=0; #1; rst=0;",
        ]
        hist = ""
        for idx, ch in enumerate(stream):
            b = int(ch)
            hist += ch
            exp = int(hist.endswith(pat_bits))
            tb_lines.append(f"din={b}; #1; clk=1; #1; clk=0; #1;")
            tb_lines.append(f'if (detected !== 1\'b{exp}) $display("FAIL {top} {idx}");')
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        w_tag = 7 if pat_bits == "1001" else 8
        suites.append((
            {"family": f"fsm_seq_{pat_bits}", "width": w_tag, "mode": "reg", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    # 8. Synchronous Vending Machine FSMs across denomination/price configurations
    vending_configs = [
        (5, 10, 15, 8),
        (1, 2, 3, 6),
        (2, 5, 7, 7),
        (10, 20, 30, 12),
        (5, 10, 20, 16),
    ]
    for v1, v2, price, w_tag in vending_configs:
        acc_w = max(4, (price + v2).bit_length())
        top = f"rtl_vending_{v1}_{v2}_p{price}"
        prompt = (
            f"Tạo module {top} kiểu FSM đồng bộ tại cạnh lên clk, reset đồng bộ rst=1 đưa tích lũy về 0, dispense=0, change=0. "
            f"Ngõ vào coin 2 bit (00: 0, 01: {v1}, 10: {v2}). Giá sản phẩm là {price}. "
            f"Tại cạnh lên clk khi rst=0, cộng mệnh giá coin vào tích lũy: nếu tổng mới >= {price} thì chốt dispense=1, "
            f"change=(tổng mới > {price}) và đưa tích lũy về 0; chưa đủ {price} thì lưu tích lũy mới và chốt dispense=0, change=0."
        )
        rtl = (
            f"module {top}(\n"
            f"    input wire clk,\n"
            f"    input wire rst,\n"
            f"    input wire [1:0] coin,\n"
            f"    output reg dispense,\n"
            f"    output reg change\n"
            f");\n"
            f"reg [{acc_w-1}:0] acc;\n"
            f"reg [{acc_w-1}:0] add_val;\n"
            f"reg [{acc_w-1}:0] next_tot;\n"
            f"always @(*) begin\n"
            f"    case (coin)\n"
            f"        2'b01: add_val = {acc_w}'d{v1};\n"
            f"        2'b10: add_val = {acc_w}'d{v2};\n"
            f"        default: add_val = {acc_w}'d0;\n"
            f"    endcase\n"
            f"    next_tot = acc + add_val;\n"
            f"end\n"
            f"always @(posedge clk) begin\n"
            f"    if (rst) begin\n"
            f"        acc <= {acc_w}'d0;\n"
            f"        dispense <= 1'b0;\n"
            f"        change <= 1'b0;\n"
            f"    end else if (next_tot >= {acc_w}'d{price}) begin\n"
            f"        acc <= {acc_w}'d0;\n"
            f"        dispense <= 1'b1;\n"
            f"        change <= (next_tot > {acc_w}'d{price}) ? 1'b1 : 1'b0;\n"
            f"    end else begin\n"
            f"        acc <= next_tot;\n"
            f"        dispense <= 1'b0;\n"
            f"        change <= 1'b0;\n"
            f"    end\n"
            f"end\n"
            f"endmodule"
        )
        stim = [(1, 0), (0, 1), (0, 2), (0, 0), (0, 2), (0, 2), (0, 1), (0, 1), (0, 1), (1, 2)]
        tb_lines = [
            f"module tb_{top}; reg clk, rst; reg [1:0] coin; wire dispense, change;",
            f"{top} dut(.clk(clk),.rst(rst),.coin(coin),.dispense(dispense),.change(change));",
            "initial begin clk=0;",
        ]
        acc = 0
        for idx, (r_v, c_v) in enumerate(stim):
            tb_lines.append(f"rst={r_v}; coin=2'd{c_v}; #1; clk=1; #1; clk=0; #1;")
            if r_v:
                acc, d_exp, ch_exp = 0, 0, 0
            else:
                tot = acc + (v1 if c_v == 1 else (v2 if c_v == 2 else 0))
                if tot >= price:
                    acc, d_exp, ch_exp = 0, 1, int(tot > price)
                else:
                    acc, d_exp, ch_exp = tot, 0, 0
            tb_lines.append(
                f'if (dispense !== 1\'b{d_exp} || change !== 1\'b{ch_exp}) $display("FAIL {top} {idx}");'
            )
        tb_lines.append(f'$display("OK {top}"); end endmodule')
        suites.append((
            {"family": "vending_fsm", "width": w_tag, "mode": "reg", "top": top, "prompt": prompt, "rtl": rtl},
            "\n".join(tb_lines),
        ))

    return suites


def build(dest):
    iv = shutil.which("iverilog") or str(HERE.parents[1] / ".eda-tools/mingw64/bin/iverilog.exe")
    vvp = shutil.which("vvp") or str(Path(iv).with_name("vvp.exe"))
    dest.mkdir(exist_ok=True, parents=True)
    data = {"train": [], "test": []}
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        wd = Path(tmp).resolve()
        # 1. Core 35 parametric operations
        for op in OPS:
            rows = [design(op, w, mode) for w in WIDTHS for mode in MODES]
            source = "\n".join(row["rtl"] + "\n" + bench(row, op[3]) for row in rows)
            (wd / "suite.v").write_text(source, encoding="ascii")
            subprocess.run([iv, "-g2005", "-o", "suite.vvp", "suite.v"], cwd=wd, check=True, timeout=90)
            log = subprocess.check_output([vvp, "suite.vvp"], cwd=wd, text=True, timeout=90)
            if "FAIL" in log or set(log.splitlines()) != {"OK " + r["top"] for r in rows}:
                raise RuntimeError(log[:4000])
            for row in rows:
                data["test" if row["width"] in HELD_OUT_WIDTHS else "train"].append(row)

        # 2. Extended sequential, counter, async-reset, popcount, shift-register, and FSM suites
        ext_suites = build_extended_sequential_and_fsm_suites()
        ext_source = "\n\n".join(r["rtl"] + "\n" + tb for r, tb in ext_suites)
        (wd / "ext_suite.v").write_text(ext_source, encoding="ascii")
        subprocess.run([iv, "-g2005", "-o", "ext_suite.vvp", "ext_suite.v"], cwd=wd, check=True, timeout=90)
        ext_log = subprocess.check_output([vvp, "ext_suite.vvp"], cwd=wd, text=True, timeout=90)
        if "FAIL" in ext_log or set(ext_log.splitlines()) != {"OK " + r["top"] for r, _ in ext_suites}:
            raise RuntimeError(ext_log[:4000])
        for row, _ in ext_suites:
            data["test" if row["width"] in HELD_OUT_WIDTHS else "train"].append(row)

    for split, rows in data.items():
        (dest / f"{split}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8",
        )
    print({k: len(v) for k, v in data.items()}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=HERE / "data")
    build(parser.parse_args().out)
