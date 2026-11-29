"""
Module: knowledge_matcher.py
Chức năng: Bộ truy xuất tri thức phần cứng kết hợp Hybrid Semantic RAG (Bilingual SVD 96-dim)
+ BM25 từ khóa song ngữ Việt–Anh + Bộ lọc siêu dữ liệu cấu trúc phần cứng (Sync/Async Reset, Seq/Comb).
Hoạt động hoàn toàn với thư viện chuẩn Python lúc runtime (tương thích mọi môi trường CLI/TaoMach.cmd).
"""

from array import array
from collections import Counter
import json
import math
import os
import re
import unicodedata

ThuMucGoc = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DuongDanDb = os.path.join(ThuMucGoc, "knowledge_base", "hardware_db.json")
DuongDanQuyTac = os.path.join(ThuMucGoc, "knowledge_base", "reflection_db.json")
DuongDanMetaRag = os.path.join(ThuMucGoc, "training", "artifacts", "semantic_rag_meta.json")
DuongDanVecRag = os.path.join(ThuMucGoc, "training", "artifacts", "semantic_rag_vecs.bin")

BASE_DIR = ThuMucGoc
DB_PATH = DuongDanDb
REFL_PATH = DuongDanQuyTac


def xoa_dau_tieng_viet(VanBan):
    """Loại bỏ dấu tiếng Việt để tìm kiếm không dấu."""
    VanBanKhongDau = str(VanBan).replace("đ", "d").replace("Đ", "D")
    VanBanKhongDau = unicodedata.normalize("NFKD", VanBanKhongDau).encode("ascii", "ignore").decode("ascii")
    return VanBanKhongDau.lower()


remove_vietnamese_accents = xoa_dau_tieng_viet

TU_DUNG = {
    "va", "thi", "la", "cac", "cho", "co", "the", "duoc", "mot", "trong", "cua", "khi", "voi", "tren",
    "tai", "den", "tu", "neu", "khong", "hoac", "nhung", "nay", "do", "ra", "vao", "theo", "bang",
    "the", "a", "an", "and", "or", "to", "of", "in", "with", "is", "for", "on", "at", "by", "from",
    "that", "this", "be", "are", "as", "it", "if", "when", "will", "should", "must", "can",
    "module", "thiet", "ke", "mach", "design", "implement", "write", "verilog", "topmodule", "chi", "tiet", "goc",
}


def tach_tu(VanBan):
    """Tách văn bản thành danh sách các từ khóa phần cứng có nghĩa (hỗ trợ cả camelCase và snake_case)."""
    TachHoa = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(VanBan))
    VanBanSach = xoa_dau_tieng_viet(TachHoa).replace("_", " ")
    DanhSachTu = re.findall(r"[a-z0-9]+", VanBanSach)
    return [Tu for Tu in DanhSachTu if len(Tu) > 1 and not Tu.isdigit() and Tu not in TU_DUNG]


tokenize = tach_tu

# Tập khái niệm phần cứng mở rộng để nhận diện chính xác họ mạch
KHAI_NIEM_PHAN_CUNG = {
    "vending_machine": {
        "triggers": ["ban nuoc", "vending", "lon nuoc", "15000", "5000", "10000", "thoi tien", "nhan tien"],
        "target_names": ["vending_machine"],
        "target_category": "Control / FSM",
    },
    "traffic_light": {
        "triggers": ["den giao thong", "traffic light", "den do", "den xanh", "nga tu", "di bo"],
        "target_names": ["traffic_light_sync", "traffic_light"],
        "target_category": "Control / FSM",
    },
    "elevator": {
        "triggers": ["thang may", "elevator", "cua thang may", "elevator controller"],
        "target_names": ["elevator_5floor_controller", "fsm", "sequence_detector"],
        "target_category": "Control / FSM",
    },
    "stepper_motor": {
        "triggers": ["dong co buoc", "stepper", "fullstep", "halfstep", "servo", "hbridge"],
        "target_names": ["stepper_motor_fullstep", "stepper_motor_halfstep", "servo_motor_pwm", "hbridge_dc_motor"],
        "target_category": "Clock & Timing",
    },
    "crc_checksum": {
        "triggers": ["crc", "crc8", "checksum", "kiem tra du chu trinh"],
        "target_names": ["crc8_generator", "checksum_calculator_8bit"],
        "target_category": "Arithmetic",
    },
    "arbiter": {
        "triggers": ["arbiter", "phan xu", "round robin", "uu tien bus"],
        "target_names": ["round_robin_arbiter", "fixed_priority_bus_arbiter"],
        "target_category": "Control / FSM",
    },
    "bin_to_bcd": {
        "triggers": ["bin to bcd", "nhi phan sang bcd", "double dabble"],
        "target_names": ["bin_to_bcd_double_dabble"],
        "target_category": "Combinational Logic",
    },
    "keypad_lock": {
        "triggers": ["khoa so", "khoa cua", "mat khau", "keypad", "safe lock", "cua cuon"],
        "target_names": ["digital_safe_lock", "digital_lock_fsm", "keypad_matrix_fsm", "automatic_rolling_door_fsm"],
        "target_category": "Control / FSM",
    },
    "decade_counter": {
        "triggers": ["dem thap phan", "decade counter", "bcd counter", "0 den 9", "quay ve 0"],
        "target_names": ["dem_thap_phan", "counter_12"],
        "target_category": "Counter",
    },
    "serial_bit_counter": {
        "triggers": ["moi canh len clk nhan mot bit", "nhan mot bit din", "dem tich luy so bit 1", "serial bit"],
        "target_names": ["serial_bit1_counter", "dem_bit_1"],
        "target_category": "Counter",
    },
    "popcount": {
        "triggers": ["dem so bit 1 trong mot tu", "dem so bit 1 song song", "population count", "popcount"],
        "target_names": ["popcount8_comb", "popcount"],
        "target_category": "Arithmetic",
    },
    "up_down_counter": {
        "triggers": ["dem len xuong", "up down counter", "up down", "len xuong"],
        "target_names": ["up_down_counter"],
        "target_category": "Counter",
    },
    "gray_counter": {
        "triggers": ["dem gray", "gray counter", "ma gray"],
        "target_names": ["gray_counter", "JC_counter"],
        "target_category": "Counter",
    },
    "counter": {
        "triggers": ["bo dem", "mach dem", "counter", "johnson", "ring counter"],
        "target_names": ["dem_thap_phan", "counter_12", "JC_counter", "ring_counter", "up_down_counter"],
        "target_category": "Counter",
    },
    "asyn_fifo": {
        "triggers": ["asyn fifo", "bat dong bo fifo", "fifo bat dong bo", "asynchronous fifo"],
        "target_names": ["asyn_fifo"],
        "target_category": "Memory / FIFO",
    },
    "fifo": {
        "triggers": ["fifo", "hang doi", "first in first out", "bo dem fifo"],
        "target_names": ["sync_fifo_8x8", "asyn_fifo"],
        "target_category": "Memory / FIFO",
    },
    "shift_register": {
        "triggers": ["thanh ghi dich", "shift register", "sipo", "piso", "dich trai", "dich phai"],
        "target_names": ["universal_shift_reg8", "right_shifter", "barrel_shifter", "LFSR"],
        "target_category": "Memory / FIFO",
    },
    "sequence_detector": {
        "triggers": ["phat hien chuoi", "sequence detector", "1011", "101", "mealy", "moore"],
        "target_names": ["seq_detect_1011_moore", "sequence_detector", "fsm"],
        "target_category": "Control / FSM",
    },
    "edge_detector": {
        "triggers": ["phat hien canh", "edge detector", "rising edge detector", "xung 1 chu ky"],
        "target_names": ["rising_edge_detector", "edge_detect", "pulse_detect"],
        "target_category": "Clock & Timing",
    },
    "pwm": {
        "triggers": ["pwm", "do rong xung", "duty cycle"],
        "target_names": ["pwm_generator_8bit", "pwm"],
        "target_category": "Clock & Timing",
    },
    "uart_tx": {
        "triggers": ["uart tx", "uart_tx", "bo phat uart", "phat uart", "tx_serial", "tx_start", "truyen uart"],
        "target_names": ["uart_tx_8n1", "uart_tx_8n1_baud", "uart_tx"],
        "target_category": "Communication / Protocol",
    },
    "uart_rx": {
        "triggers": ["uart rx", "uart_rx", "bo thu uart", "thu uart", "rx_serial", "rx_data", "nhan uart"],
        "target_names": ["uart_rx_8n1", "uart_rx"],
        "target_category": "Communication / Protocol",
    },
    "uart": {
        "triggers": ["uart", "8n1", "8 n 1", "baud", "truyen noi tiep"],
        "target_names": ["uart_tx_8n1", "uart_tx_8n1_baud", "uart_rx_8n1"],
        "target_category": "Communication / Protocol",
    },
    "spi": {
        "triggers": ["spi", "mosi", "miso", "sclk"],
        "target_names": ["spi_master_8bit"],
        "target_category": "Communication / Protocol",
    },
    "debouncer": {
        "triggers": ["chong doi", "debounc", "chong rung"],
        "target_names": ["debouncer_sync"],
        "target_category": "Clock & Timing",
    },
    "seven_seg": {
        "triggers": ["7 doan", "7 thanh", "seven seg", "7seg", "led 7"],
        "target_names": ["seven_seg_hex_cathode", "seven_seg_hex_anode"],
        "target_category": "Combinational Logic",
    },
    "priority_encoder": {
        "triggers": ["ma hoa uu tien", "priority encoder"],
        "target_names": ["priority_encoder_8to3", "priority_encoder_4to2"],
        "target_category": "Combinational Logic",
    },
    "decoder": {
        "triggers": ["bo giai ma", "giai ma nhi phan", "decoder 2", "decoder 3", "2 sang 4", "3 sang 8"],
        "target_names": ["decoder_3to8", "decoder_2to4"],
        "target_category": "Combinational Logic",
    },
    "regfile": {
        "triggers": ["register file", "tap thanh ghi", "tep thanh ghi", "regfile"],
        "target_names": ["regfile_8x8", "regfile_4x8"],
        "target_category": "Memory / FIFO",
    },
    "lfsr": {
        "triggers": ["lfsr", "gia ngau nhien", "hoi tiep tuyen tinh"],
        "target_names": ["LFSR", "lfsr_8bit"],
        "target_category": "Counter",
    },
    "multi_booth_8bit": {
        "triggers": ["booth multiplier", "nhan booth", "booth", "nhan 8 bit"],
        "target_names": ["multi_booth_8bit", "multi_8bit", "multi_16bit"],
        "target_category": "Arithmetic",
    },
    "multiplier": {
        "triggers": ["bo nhan", "mach nhan", "multiplier", "phep nhan"],
        "target_names": ["multi_8bit", "multi_16bit", "multi_booth_8bit", "multi_pipe_4bit", "multi_pipe_8bit"],
        "target_category": "Arithmetic",
    },
    "adder_bcd": {
        "triggers": ["adder bcd", "cong bcd", "bcd adder"],
        "target_names": ["adder_bcd"],
        "target_category": "Arithmetic",
    },
    "adder": {
        "triggers": ["bo cong", "mach cong", "adder", "full adder", "half adder"],
        "target_names": ["adder_8bit", "adder_16bit", "adder_32bit", "adder_bcd"],
        "target_category": "Arithmetic",
    },
    "divider": {
        "triggers": ["bo chia", "mach chia", "divider", "radix2 div"],
        "target_names": ["div_16bit", "radix2_div"],
        "target_category": "Arithmetic",
    },
    "comparator": {
        "triggers": ["bo so sanh", "mach so sanh", "comparator"],
        "target_names": ["comparator_3bit", "comparator_4bit"],
        "target_category": "Arithmetic",
    },
    "alu": {
        "triggers": ["alu", "arithmetic logic unit", "khoi alu"],
        "target_names": ["alu8_flags", "alu"],
        "target_category": "Arithmetic",
    },
    "top_soc": {
        "triggers": ["soc", "ai accelerator", "cpu controller", "dma 8237", "ai core"],
        "target_names": ["top_soc"],
        "target_category": "SoC / Processor",
    },
    "barrel_shifter": {
        "triggers": ["barrel shifter", "dich vong"],
        "target_names": ["barrel_shifter", "right_shifter"],
        "target_category": "Combinational Logic",
    },
    "frequency_divider": {
        "triggers": ["chia tan", "chia tan so", "freq div", "frequency divider"],
        "target_names": ["freq_div", "freq_divbyeven", "freq_divbyodd", "freq_divbyfrac"],
        "target_category": "Clock & Timing",
    },
}

HARDWARE_CONCEPTS = KHAI_NIEM_PHAN_CUNG

_SEMANTIC_CACHE = None


def _load_semantic_index():
    global _SEMANTIC_CACHE
    if _SEMANTIC_CACHE is not None:
        return _SEMANTIC_CACHE
    if not (os.path.exists(DuongDanMetaRag) and os.path.exists(DuongDanVecRag)):
        _SEMANTIC_CACHE = False
        return False
    try:
        with open(DuongDanMetaRag, "r", encoding="utf-8") as f:
            meta = json.load(f)
        n_docs = meta["n_docs"]
        v_size = meta["vocab_size"]
        dim = meta["dim"]
        raw = array("f")
        with open(DuongDanVecRag, "rb") as bf:
            raw.fromfile(bf, (n_docs + v_size) * dim)
        doc_flat = raw[: n_docs * dim]
        proj_flat = raw[n_docs * dim :]
        id_to_row = {doc_id: idx for idx, doc_id in enumerate(meta["doc_ids"])}
        _SEMANTIC_CACHE = {
            "dim": dim,
            "vocab": meta["vocab"],
            "idf": meta["idf"],
            "id_to_row": id_to_row,
            "doc_flat": doc_flat,
            "proj_flat": proj_flat,
        }
        return _SEMANTIC_CACHE
    except Exception:
        _SEMANTIC_CACHE = False
        return False


class KnowledgeMatcher:
    """Bộ tra cứu tri thức phần cứng Hybrid (Dense Bilingual SVD + BM25 + Structural Filter)."""

    def __init__(self, DuongDanCoSo=DuongDanDb, DuongDanPhanChieu=DuongDanQuyTac, db_path=None, refl_path=None):
        self.DuongDanDb = db_path if db_path is not None else DuongDanCoSo
        self.DuongDanQuyTac = refl_path if refl_path is not None else DuongDanPhanChieu
        self.db_path = self.DuongDanDb
        self.refl_path = self.DuongDanQuyTac
        self.DanhSachMau = []
        self.QuyTacPhanChieu = []
        self._tai_du_lieu()

    def _tai_du_lieu(self):
        if os.path.exists(self.DuongDanDb):
            with open(self.DuongDanDb, "r", encoding="utf-8", errors="replace") as TepTin:
                self.DanhSachMau = json.load(TepTin)
        if os.path.exists(self.DuongDanQuyTac):
            with open(self.DuongDanQuyTac, "r", encoding="utf-8", errors="replace") as TepTin:
                self.QuyTacPhanChieu = json.load(TepTin)
        self.entries = self.DanhSachMau
        self.reflection_rules = self.QuyTacPhanChieu

    def _query_semantic_vector(self, VanBanTruyVan, sem):
        toks = tach_tu(VanBanTruyVan)
        bigrams = [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
        tf = Counter(toks + bigrams)
        vocab = sem["vocab"]
        idf = sem["idf"]
        dim = sem["dim"]
        proj = sem["proj_flat"]

        q_vec = [0.0] * dim
        has_hit = False
        for term, cnt in tf.items():
            v_idx = vocab.get(term)
            if v_idx is not None:
                has_hit = True
                w = (1.0 + math.log(cnt)) * idf[v_idx]
                base = v_idx * dim
                for d in range(dim):
                    q_vec[d] += w * proj[base + d]
        if not has_hit:
            return None
        norm = math.sqrt(sum(x * x for x in q_vec))
        if norm <= 1e-8:
            return None
        return [x / norm for x in q_vec]

    def search(
        self,
        VanBanSpec,
        TopK=3,
        spec_text=None,
        top_k=None,
        synchronous_reset=None,
        asynchronous_reset=None,
        sequential=None,
    ):
        """Tìm kiếm mẫu phần cứng phù hợp nhất kết hợp ngữ nghĩa song ngữ, từ khóa và cấu trúc mạch."""
        VanBanCanTim = spec_text if spec_text is not None else VanBanSpec
        SoLuongCanLay = top_k if top_k is not None else TopK

        if not self.DanhSachMau:
            return None, "CUSTOM", 0.0, []

        VanBanChuanHoa = xoa_dau_tieng_viet(VanBanCanTim)
        TuKhoaTruyVan = tach_tu(VanBanCanTim)
        TapTuKhoa = set(TuKhoaTruyVan)

        # Tự suy luận cấu trúc nếu caller không truyền tường minh
        if sequential is None:
            if re.search(r"\b(?:to hop|combinational)\b", VanBanChuanHoa) and not re.search(r"\b(?:clk|clock|posedge|negedge)\b", VanBanChuanHoa):
                sequential = False
            elif re.search(r"\b(?:clk|clock|canh len|canh xuong|posedge|negedge|tuan tu|fsm)\b", VanBanChuanHoa):
                sequential = True
        if synchronous_reset is None and re.search(r"(?:reset|rst)\s+dong bo|synchronous reset|sync reset", VanBanChuanHoa):
            if not re.search(r"bat dong bo|asynchronous", VanBanChuanHoa):
                synchronous_reset = True
        if asynchronous_reset is None and re.search(r"bat dong bo|asynchronous reset|async reset", VanBanChuanHoa):
            asynchronous_reset = True

        KhaiNiemKhop = []
        for DuLieuKhaiNiem in KHAI_NIEM_PHAN_CUNG.values():
            if any(TuKichHoat in VanBanChuanHoa for TuKichHoat in DuLieuKhaiNiem["triggers"]):
                KhaiNiemKhop.append(DuLieuKhaiNiem)

        sem = _load_semantic_index()
        q_vec = self._query_semantic_vector(VanBanCanTim, sem) if sem else None
        dim = sem["dim"] if sem else 0
        doc_flat = sem["doc_flat"] if sem else None
        id_to_row = sem["id_to_row"] if sem else {}

        DanhSachChamDiem = []
        TenDaGap = set()

        for Muc in self.DanhSachMau:
            DiemSo = 0.0
            TenMuc = (Muc.get("name") or "").lower()
            TenModule = (Muc.get("module_name") or "").lower()
            DanhMuc = Muc.get("category") or ""
            TuKhoaMuc = [xoa_dau_tieng_viet(Tu) for Tu in (Muc.get("keywords") or [])]

            # 1. Điểm tương đồng ngữ nghĩa song ngữ (SVD 96 chiều)
            if q_vec is not None:
                d_row = id_to_row.get(Muc.get("id"))
                if d_row is not None:
                    base = d_row * dim
                    cos_sim = 0.0
                    for d in range(dim):
                        cos_sim += q_vec[d] * doc_flat[base + d]
                    if cos_sim > 0.08:
                        DiemSo += cos_sim * 1.65

            # 2. Khớp khái niệm phần cứng trực tiếp
            for DuLieu in KhaiNiemKhop:
                target_lower = [t.lower() for t in DuLieu["target_names"]]
                if TenMuc in target_lower or TenModule in target_lower:
                    DiemSo += 1.6
                elif DanhMuc == DuLieu.get("target_category"):
                    DiemSo += 0.35

            # 3. Khớp từ khóa với tên module, keywords và spec_vi
            for Tu in TapTuKhoa:
                if Tu == TenMuc or Tu == TenModule:
                    DiemSo += 0.85
                elif len(Tu) >= 3 and (Tu in TenMuc or Tu in TenModule):
                    DiemSo += 0.32
                if any(Tu == Kw for Kw in TuKhoaMuc):
                    DiemSo += 0.22

            SpecViNgan = xoa_dau_tieng_viet((Muc.get("spec_vi") or "")[:240])
            TapTuDich = set(tach_tu(TenMuc + " " + TenModule + " " + " ".join(TuKhoaMuc) + " " + SpecViNgan))
            if TapTuDich:
                GiaoDiem = TapTuKhoa.intersection(TapTuDich)
                DiemSo += (len(GiaoDiem) / float(max(4, min(len(TapTuDich), 18)))) * 0.75

            # 4. Thưởng / Phạt cấu trúc phần cứng (Structural Alignment)
            LaTuanTuMuc = Muc.get("is_sequential")
            if sequential is not None and LaTuanTuMuc is not None:
                if bool(sequential) == bool(LaTuanTuMuc):
                    DiemSo += 0.20
                else:
                    DiemSo -= 0.45

            KieuReset = Muc.get("reset_type", "")
            if synchronous_reset and KieuReset.startswith("async"):
                DiemSo -= 0.65
            elif synchronous_reset and KieuReset.startswith("sync"):
                DiemSo += 0.25
            if asynchronous_reset and KieuReset.startswith("sync"):
                DiemSo -= 0.55
            elif asynchronous_reset and KieuReset.startswith("async"):
                DiemSo += 0.25

            if Muc.get("quartus_verified"):
                DiemSo += 0.08

            if DiemSo > 0.25:
                DoTinCay = min(1.0, DiemSo / 3.0)
                DanhSachChamDiem.append((DiemSo, DoTinCay, Muc))

        DanhSachChamDiem.sort(key=lambda x: x[0], reverse=True)
        if not DanhSachChamDiem:
            return None, "CUSTOM", 0.0, []

        MauDuyNhat = []
        for DiemGoc, DoTinCay, Muc in DanhSachChamDiem:
            TenMod = Muc.get("module_name") or Muc.get("name")
            if TenMod not in TenDaGap:
                TenDaGap.add(TenMod)
                MauDuyNhat.append(Muc)
            if len(MauDuyNhat) >= SoLuongCanLay:
                break

        DiemCaoNhat, DoTinCayCaoNhat, MauTotNhat = DanhSachChamDiem[0]
        if DoTinCayCaoNhat >= 0.70:
            LoaiKhop = "EXACT"
        elif DoTinCayCaoNhat >= 0.35:
            LoaiKhop = "SIMILAR"
        else:
            LoaiKhop = "CUSTOM"

        return MauTotNhat, LoaiKhop, round(DoTinCayCaoNhat, 3), MauDuyNhat
