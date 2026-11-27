"""
Module: verilog_linter.py
Mô tả: Bộ kiểm tra tĩnh cấu trúc RTL & dọn dẹp cú pháp chuẩn IEEE 1364-2001/2005 cho Quartus II.
Phát hiện sớm: Inferred Latch, trộn Blocking/Non-blocking, lệch kiểu Reset (Sync/Async),
cú pháp SystemVerilog không tương thích Quartus II 13.0sp1, và lỗi cân bằng khối.
"""

import os
import re


class VerilogLinter:
    """Bộ kiểm tra tĩnh và chuẩn hóa cú pháp Verilog RTL và Testbench."""

    @staticmethod
    def strip_comments(MaNguon):
        MaSach = re.sub(r"/\*.*?\*/", "", MaNguon, flags=re.S)
        MaSach = re.sub(r"//[^\n]*", "", MaSach)
        return MaSach

    @staticmethod
    def parse_module_ports(MaNguon):
        """Phân tích đầy đủ cổng module Verilog (hỗ trợ cả #(parameter ...), ANSI và Verilog-1995)."""
        MaSach = VerilogLinter.strip_comments(MaNguon)
        KhopMod = re.search(
            r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\s*(#\s*\([^;]*?\))?\s*\((.*?)\)\s*;",
            MaSach,
            flags=re.S,
        )
        if not KhopMod:
            return None, []

        TenModule = KhopMod.group(1)
        KhoiThamSo = KhopMod.group(2) or ""
        KhoiCong = KhopMod.group(3) or ""

        ThamSo = {}
        for pm in re.finditer(r"\bparameter\b(?:\s+\w+)?\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\d+)", MaSach):
            ThamSo[pm.group(1)] = int(pm.group(2))

        def tinh_do_rong(msb_s, lsb_s):
            if msb_s is None or lsb_s is None:
                return 1, None, None
            em, el = msb_s.strip(), lsb_s.strip()
            for k, v in ThamSo.items():
                em = re.sub(r"\b" + re.escape(k) + r"\b", str(v), em)
                el = re.sub(r"\b" + re.escape(k) + r"\b", str(v), el)
            try:
                if re.fullmatch(r"[0-9+\-*/ ()]+", em) and re.fullmatch(r"[0-9+\-*/ ()]+", el):
                    v_msb, v_lsb = int(eval(em)), int(eval(el))
                    return max(1, abs(v_msb - v_lsb) + 1), str(v_msb), str(v_lsb)
            except Exception:
                pass
            return 8, msb_s.strip(), lsb_s.strip()

        DanhSachCong = []
        TuKhoaCam = {"input", "output", "inout", "wire", "reg", "logic", "signed", "unsigned", "module", "endmodule"}

        if re.search(r"\b(?:input|output|inout)\b", KhoiCong):
            HuongHienTai = "input"
            DoRongHienTai, MsbHienTai, LsbHienTai = 1, None, None
            for Phan in KhoiCong.split(","):
                Phan = Phan.strip()
                if not Phan:
                    continue
                KhopHuong = re.match(r"^(input|output|inout)\b(.*)$", Phan, flags=re.S)
                if KhopHuong:
                    HuongHienTai = KhopHuong.group(1)
                    ConLai = re.sub(r"\b(?:wire|reg|logic|signed|unsigned)\b", " ", KhopHuong.group(2))
                    KhopRong = re.search(r"\[\s*([^:\]]+)\s*:\s*([^\]]+)\s*\]", ConLai)
                    if KhopRong:
                        DoRongHienTai, MsbHienTai, LsbHienTai = tinh_do_rong(KhopRong.group(1), KhopRong.group(2))
                    else:
                        DoRongHienTai, MsbHienTai, LsbHienTai = 1, None, None
                    KhopTen = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=.*)?$", ConLai.strip())
                else:
                    KhopTen = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=.*)?$", Phan)

                if KhopTen and KhopTen.group(1).lower() not in TuKhoaCam:
                    TenCong = KhopTen.group(1)
                    DanhSachCong.append({
                        "name": TenCong,
                        "direction": HuongHienTai,
                        "width": DoRongHienTai,
                        "msb": MsbHienTai,
                        "lsb": LsbHienTai,
                        "is_bus": DoRongHienTai > 1,
                        "has_param": bool(KhoiThamSo),
                    })
        else:
            ThanModule = MaSach[KhopMod.end():]
            for KhaiBao in re.finditer(
                r"\b(input|output|inout)\b\s*(?:wire|reg|logic|signed|unsigned|\s)*(\[\s*[^:\]]+\s*:\s*[^\]]+\s*\])?\s*([^;]+);",
                ThanModule,
            ):
                Huong, ChuoiRong, ChuoiTen = KhaiBao.group(1), KhaiBao.group(2), KhaiBao.group(3)
                if ChuoiRong:
                    kr = re.search(r"\[\s*([^:\]]+)\s*:\s*([^\]]+)\s*\]", ChuoiRong)
                    DoRong, Msb, Lsb = tinh_do_rong(kr.group(1), kr.group(2))
                else:
                    DoRong, Msb, Lsb = 1, None, None
                for MucTen in ChuoiTen.split(","):
                    kt = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)", MucTen)
                    if kt and kt.group(1).lower() not in TuKhoaCam:
                        DanhSachCong.append({
                            "name": kt.group(1),
                            "direction": Huong,
                            "width": DoRong,
                            "msb": Msb,
                            "lsb": Lsb,
                            "is_bus": DoRong > 1,
                            "has_param": bool(KhoiThamSo),
                        })

        return TenModule, DanhSachCong

    @staticmethod
    def sanitize_verilog_code(MaNguon, normalize_sv=False):
        """Dọn dẹp các lỗi cú pháp phổ biến trong mã Verilog (và chuẩn hóa SV sang Verilog-2001 khi cần)."""
        def SuaKyTuPhanTram(Khop):
            NoiDung = Khop.group(0)
            NoiDung = re.sub(r"%!", r" PERCENT!", NoiDung)
            NoiDung = re.sub(r"100%(?!%|[0-9a-zA-Z])", r"100 PERCENT", NoiDung)
            return NoiDung

        MaNguon = re.sub(r"\$display\s*\([^;]+;", SuaKyTuPhanTram, MaNguon)
        MaNguon = re.sub(r",\s*\)", r"\n)", MaNguon)

        # Tự vá lỗi kinh điển của LLM: mở 'begin' trong 'function ... endfunction' nhưng quên đóng 'end'
        def _sua_function_thieu_end(KhopFn):
            KhoiFn = KhopFn.group(0)
            SachFn = VerilogLinter.strip_comments(KhoiFn)
            SoBegin = len(re.findall(r"\bbegin\b", SachFn))
            SoEnd = len(re.findall(r"\bend\b", SachFn))
            if SoBegin == SoEnd + 1:
                return re.sub(r"\bendfunction\b", "end\nendfunction", KhoiFn, count=1)
            return KhoiFn

        MaNguon = re.sub(r"\bfunction\b.*?\bendfunction\b", _sua_function_thieu_end, MaNguon, flags=re.S)

        if normalize_sv:
            MaNguon = re.sub(r"\balways_comb\b", "always @(*)", MaNguon)
            MaNguon = re.sub(r"\balways_ff\s*@", "always @", MaNguon)
            MaNguon = re.sub(r"\binput\s+logic\b", "input wire", MaNguon)
            # Chuẩn hóa 'for (integer i = ...)' / 'for (int i = ...)' về chuẩn Verilog-2001 cho Quartus II 13.0sp1 (Error 10839)
            BienVongLap = []
            for m_for in re.finditer(r"\bfor\s*\(\s*(?:integer|int)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=", MaNguon):
                if m_for.group(1) not in BienVongLap:
                    BienVongLap.append(m_for.group(1))
            if BienVongLap:
                MaNguon = re.sub(r"\bfor\s*\(\s*(?:integer|int)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=", r"for (\1 =", MaNguon)
                MaSachTam = VerilogLinter.strip_comments(MaNguon)
                CanKhaiBao = [
                    v for v in BienVongLap
                    if not re.search(r"\binteger\s+[^;]*\b" + re.escape(v) + r"\b", MaSachTam)
                ]
                if CanKhaiBao:
                    DongInt = "integer " + ", ".join(CanKhaiBao) + ";\n"
                    if re.search(r"\balways\b", MaNguon):
                        MaNguon = re.sub(r"\balways\b", DongInt + "always", MaNguon, count=1)
                    else:
                        MaNguon = re.sub(r"\bendmodule\b", DongInt + "endmodule", MaNguon, count=1)
            if re.search(r"\boutput\s+logic\b", MaNguon):
                MaSach = VerilogLinter.strip_comments(MaNguon)
                GanTrongAlways = set(
                    m.group(1)
                    for blk in re.finditer(r"\balways\s*@[^;]+?\bbegin\b(.*?)\bend\b", MaSach, flags=re.S)
                    for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:<=|=)(?!=)", blk.group(1))
                )
                def _thay_out_logic(m):
                    ten = m.group(2)
                    kieu = "reg" if ten in GanTrongAlways else "wire"
                    return f"output {kieu} {m.group(1) or ''}{ten}"
                MaNguon = re.sub(
                    r"\boutput\s+logic\s*((?:signed\s*)?(?:\[[^\]]+\]\s*)?)([A-Za-z_][A-Za-z0-9_]*)\b",
                    _thay_out_logic,
                    MaNguon,
                )

        return MaNguon

    @staticmethod
    def sanitize_file(DuongDanFile):
        """Đọc, chuẩn hóa cú pháp và lưu lại file Verilog nếu có lỗi."""
        if not os.path.exists(DuongDanFile):
            return False, "File không tồn tại"

        with open(DuongDanFile, "r", encoding="utf-8", errors="replace") as TepTin:
            NoiDungGoc = TepTin.read()

        LaTb = os.path.basename(DuongDanFile).startswith("tb_")
        NoiDungSach = VerilogLinter.sanitize_verilog_code(NoiDungGoc, normalize_sv=not LaTb)

        if NoiDungSach != NoiDungGoc:
            with open(DuongDanFile, "w", encoding="utf-8") as TepTin:
                TepTin.write(NoiDungSach)
            return True, "Đã chuẩn hóa cú pháp Verilog-2001"
        return False, "Chuẩn cú pháp"

    @staticmethod
    def lint_check(MaNguon, contract=None):
        """Kiểm tra tĩnh toàn diện: cân bằng khối, chốt ẩn (latch), blocking/non-blocking và kiểu reset."""
        DanhSachLoi = []
        CanhBao = []
        MaSach = VerilogLinter.strip_comments(MaNguon)

        # 1. Cặp begin/end, case/endcase, module/endmodule
        SoLuongBegin = len(re.findall(r"\bbegin\b", MaSach))
        SoLuongEnd = len(re.findall(r"\bend\b", MaSach))
        if SoLuongBegin != SoLuongEnd:
            DanhSachLoi.append(f"Lệch số lượng khối: {SoLuongBegin} 'begin' so với {SoLuongEnd} 'end'")

        SoLuongCase = len(re.findall(r"\bcase\b|\bcasex\b|\bcasez\b", MaSach))
        SoLuongEndcase = len(re.findall(r"\bendcase\b", MaSach))
        if SoLuongCase != SoLuongEndcase:
            DanhSachLoi.append(f"Lệch số lượng case: {SoLuongCase} 'case' so với {SoLuongEndcase} 'endcase'")

        SoLuongModule = len(re.findall(r"\bmodule\b", MaSach))
        SoLuongEndmodule = len(re.findall(r"\bendmodule\b", MaSach))
        if SoLuongModule != SoLuongEndmodule:
            DanhSachLoi.append(f"Lệch module: {SoLuongModule} 'module' so với {SoLuongEndmodule} 'endmodule'")

        SoLuongFn = len(re.findall(r"\bfunction\b", MaSach))
        SoLuongEndFn = len(re.findall(r"\bendfunction\b", MaSach))
        if SoLuongFn != SoLuongEndFn:
            DanhSachLoi.append(f"Lệch khối hàm: {SoLuongFn} 'function' so với {SoLuongEndFn} 'endfunction'")

        if re.search(r'\$display\s*\([^"]*"[^"]*%![^"]*"', MaNguon):
            DanhSachLoi.append("Phát hiện format '%!' không hợp lệ trong lệnh $display")

        # 2. Kiểm tra chuyên sâu cho khối always tổ hợp & tuần tự
        for KhopAlways in re.finditer(
            r"\balways\s*@\s*\(([^()]*)\)\s*(?:begin\b(.*?)\bend\b|([^;]+;))",
            MaSach,
            flags=re.S,
        ):
            Nhay = KhopAlways.group(1).strip()
            Than = (KhopAlways.group(2) or KhopAlways.group(3) or "").strip()
            LaTuanTu = bool(re.search(r"\b(?:posedge|negedge)\b", Nhay))

            if not LaTuanTu:
                # Khối tổ hợp: cảnh báo nếu dùng non-blocking '<='
                if re.search(r"<=", Than):
                    CanhBao.append("Non-blocking assignment '<=' inside combinational always @(*); prefer '='.")
                # Kiểm tra nguy cơ Inferred Latch khi có if không có else hoặc case thiếu default mà không gán mặc định đầu khối
                DongDau = Than.split("\n", 1)[0].strip()
                CoGanMacDinhDauKhoi = bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*(?:\[[^\]]*\])?\s*=(?!=)", DongDau))
                if not CoGanMacDinhDauKhoi:
                    if re.search(r"\bcase[xz]?\b", Than) and not re.search(r"\bdefault\s*:", Than):
                        CanhBao.append(
                            "Potential inferred latch: case statement in combinational always @(*) lacks a 'default:' branch or default assignment."
                        )
                    SoIf = len(re.findall(r"\bif\s*\(", Than))
                    SoElse = len(re.findall(r"\belse\b", Than))
                    if SoIf > 0 and SoElse == 0:
                        CanhBao.append(
                            "Potential inferred latch: 'if' without 'else' or default top-of-block assignment in combinational always @(*)."
                        )
            else:
                # Khối tuần tự: kiểm tra gán '=' ngoài vòng lặp for
                ThanKhongFor = re.sub(r"\bfor\s*\([^)]*\)", "", Than)
                if re.search(r"(?<![<>!=])=(?!=)", ThanKhongFor):
                    CanhBao.append("Blocking assignment '=' inside clocked always block; use non-blocking '<=' for registers.")

        # 3. Kiểm tra cú pháp SystemVerilog không tương thích Quartus II 13.0sp1
        if re.search(r"\b(?:always_ff|always_comb|always_latch|logic|typedef|enum)\b", MaSach):
            CanhBao.append("SystemVerilog keywords detected (logic/always_ff/always_comb/enum); Quartus II 13.0sp1 requires strict Verilog-2001.")

        # 4. Kiểm tra khớp kiểu reset với Contract (nếu có)
        if isinstance(contract, dict):
            SyncRst = contract.get("synchronous_reset")
            AsyncRst = contract.get("asynchronous_reset")
            if SyncRst:
                for s in re.findall(r"always\s*@\s*\(([^()]*)\)", MaSach):
                    if re.search(r"\b(?:posedge|negedge)\s+" + re.escape(SyncRst) + r"\b", s):
                        DanhSachLoi.append(
                            f"Reset '{SyncRst}' must be synchronous, not in sensitivity list 'always @({s})'."
                        )
            if isinstance(AsyncRst, dict) and AsyncRst.get("name"):
                TenAsync = AsyncRst["name"]
                CanhAsync = AsyncRst.get("edge", "posedge")
                CoNhayAsync = any(
                    re.search(r"\b" + re.escape(CanhAsync) + r"\s+" + re.escape(TenAsync) + r"\b", s)
                    for s in re.findall(r"always\s*@\s*\(([^()]*)\)", MaSach)
                )
                if not CoNhayAsync:
                    DanhSachLoi.append(
                        f"Asynchronous reset '{TenAsync}' requires '{CanhAsync} {TenAsync}' in clocked sensitivity list."
                    )

        return {
            "valid": len(DanhSachLoi) == 0,
            "issues": DanhSachLoi,
            "warnings": CanhBao,
        }


if __name__ == "__main__":
    MauThu = '''module test #(parameter W=8)(input [W-1:0] a, output reg [W-1:0] y);
    always @(*) begin if (a[0]) y = a; end
    endmodule'''
    print("Cổng trích xuất:", VerilogLinter.parse_module_ports(MauThu))
    print("Kết quả kiểm tra:", VerilogLinter.lint_check(MauThu))
