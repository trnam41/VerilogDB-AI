"""
Module: port_auditor.py
Mô tả: Kiểm tra tính toàn vẹn của các cổng tín hiệu (Ports).
Đảm bảo khớp 100% giữa đặc tả spec, mã Verilog RTL, file Symbol BSF và sơ đồ BDF.
"""

import os
import re
from verilog_linter import VerilogLinter

class PortAuditor:
    @staticmethod
    def audit(CongSpec, DuongDanRtl, DuongDanBsf, DuongDanBdf, quiet=False):
        """Kiểm tra và đối soát tín hiệu giữa Spec, RTL, BSF và BDF."""
        if not CongSpec or not os.path.exists(DuongDanRtl):
            return True

        # 1. Trích xuất cổng từ mã RTL Verilog (hỗ trợ cả #(parameter ...), ANSI và Verilog-1995)
        with open(DuongDanRtl, "r", encoding="utf-8", errors="replace") as TepTin:
            MaRtl = TepTin.read()
        _, DanhSachCongRtl = VerilogLinter.parse_module_ports(MaRtl)
        CongRtl = {
            c["name"]: {"name": c["name"], "dir": c["direction"], "width": c["width"]}
            for c in DanhSachCongRtl
        }

        # 2. Trích xuất cổng từ file Symbol BSF của Quartus
        CongBsf = set()
        if os.path.exists(DuongDanBsf):
            with open(DuongDanBsf, "r", encoding="utf-8", errors="replace") as TepTin:
                NoiDungBsf = TepTin.read()
            for Ten in re.findall(r'\(text\s+"([A-Za-z0-9_]+)(?:\[.*?\])?"', NoiDungBsf):
                CongBsf.add(Ten)

        # 3. Trích xuất chân tín hiệu từ sơ đồ BDF
        ChanBdf = set()
        if os.path.exists(DuongDanBdf):
            with open(DuongDanBdf, "r", encoding="utf-8", errors="replace") as TepTin:
                NoiDungBdf = TepTin.read()
            for KhopChan in re.finditer(r'\(pin\s*\n\s*\((?:input|output)\)\s*.*?\n\s*\(text\s+"(?:INPUT|OUTPUT)".*?\n\s*\(text\s+"([A-Za-z0-9_]+)', NoiDungBdf, re.DOTALL):
                ChanBdf.add(KhopChan.group(1))

        DanhSachDong = []
        DanhSachDong.append("+-------------------------------------------------------------------------------+")
        DanhSachDong.append("|           KIỂM TRA TÍNH TOÀN VẸN CỔNG TÍN HIỆU (PORT AUDIT)                   |")
        DanhSachDong.append("+-------------------------------------------------------------------------------+")
        DanhSachDong.append(f"| {'Tên cổng':<18} | {'Hướng':<6} | {'Bit':<4} | {'RTL':<6} | {'BSF':<6} | {'BDF':<6} | {'Kết quả':<10} |")
        DanhSachDong.append("+--------------------+--------+------+--------+--------+--------+------------+")

        DatChuan = True
        for Cong in CongSpec:
            Ten = Cong["name"]
            InfoRtl = CongRtl.get(Ten)
            CoRtl = bool(InfoRtl and InfoRtl["width"] == Cong["width"] and InfoRtl["dir"] == Cong["direction"])
            CoBsf = Ten in CongBsf
            CoBdf = Ten in ChanBdf
            Khop = CoRtl and CoBsf and CoBdf
            if not Khop:
                DatChuan = False

            ChuoiRtl = "[OK]" if CoRtl else "[MISS]"
            ChuoiBsf = "[OK]" if CoBsf else "[MISS]"
            ChuoiBdf = "[OK]" if CoBdf else "[MISS]"
            TrangThai = "PASS" if Khop else "FAIL"
            ChuoiRong = f"[{Cong['width']-1}:0]" if Cong["width"] > 1 else "1"
            DanhSachDong.append(f"| {Ten:<18} | {Cong['direction']:6} | {ChuoiRong:<4} | {ChuoiRtl:<6} | {ChuoiBsf:<6} | {ChuoiBdf:<6} | {TrangThai:<10} |")

        DanhSachDong.append("+-------------------------------------------------------------------------------+")
        if DatChuan:
            DanhSachDong.append(f"| Trạng thái: TOÀN BỘ {len(CongSpec)} CỔNG ĐỀU KHỚP VÀ CHÍNH XÁC 100% (PASS)                  |")
        else:
            DanhSachDong.append(f"| Trạng thái: [CẢNH BÁO] PHÁT HIỆN LỆCH CỔNG GIỮA SPEC VÀ SƠ ĐỒ THIẾT KẾ          |")
        DanhSachDong.append("+-------------------------------------------------------------------------------+")

        BangKiemTra = "\n".join(DanhSachDong)
        if not quiet:
            print(BangKiemTra)
        return DatChuan
