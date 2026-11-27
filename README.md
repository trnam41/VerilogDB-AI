# VerilogDB-AI — Hệ Thống AI Sinh Vi Mạch Số Từ Ngôn Ngữ Tự Nhiên Sang Quartus II

**VerilogDB-AI** là hệ thống tác tử AI thiết kế vi mạch số (Autonomous Spec-to-RTL & Quartus Pipeline) có khả năng đọc yêu cầu thiết kế bằng **tiếng Việt hoặc tiếng Anh**, tự động lập hợp đồng kiểm thử, sinh mã **Verilog-2001 synthesizable**, mô phỏng kiểm chứng vòng kín và xuất hoàn chỉnh dự án **Altera Quartus II** (`.qpf`, `.qsf`, `.sdc`, `.bsf`, `.bdf`, `.vwf`, `.sof`).

> Xem hướng dẫn viết yêu cầu không mơ hồ, không xung đột tại **[README_PROMPT.md](README_PROMPT.md)**.

---

## 1. Kiến Trúc Hệ Thống

```mermaid
flowchart LR
    A["Yêu cầu Tự nhiên<br/>(Tiếng Việt / Anh)"] --> B["1. Contract Planner<br/>& AST Math Oracle<br/>(design.py, design_contract.py)"]
    B --> C["2. Bilingual Semantic RAG<br/>SVD-96 + Structural Filter<br/>(knowledge_matcher.py)"]
    C --> D["3. Qwen2.5-Coder-7B<br/>+ KL-Anchored LoRA<br/>(local_api.py)"]
    D --> E["4. Static Verilog-2001 Linter<br/>& SV Normalizer<br/>(verilog_linter.py)"]
    E --> F["5. Icarus / ModelSim<br/>Self-Checking Simulation<br/>(model_flow.py)"]
    F -->|Lỗi cú pháp / Logic| G["Dynamic-Temp Repair Loop<br/>+ Reflection DB"]
    G --> D
    F -->|100% PASS| H["6. Quartus II Full Compile<br/>TimeQuest STA + PPA Guard<br/>+ BSF / BDF / VWF"]
    H --> I["7. Data Flywheel<br/>(flywheel.py)<br/>Tự nạp ngược VerilogDB"]
    I --> C
```

---

## 2. Thông Số Mô Hình & Kho Dữ Liệu `VerilogDB`

### 2.1. Quy mô mô hình cục bộ (Chạy Offline 100%)
| Thành phần | Tệp | Số tham số | Dung lượng | Vai trò |
| :--- | :--- | ---: | :---: | :--- |
| **Base LLM** (`Qwen2.5-Coder-7B-Instruct`) | `qwen2.5-coder-7b-instruct-q4_k_m.gguf` | **7.615.616.512** (~7,62B) | 4,68 GB *(tải rời)* | Hiểu ngôn ngữ tự nhiên, lập JSON contract & sinh RTL |
| **Output LoRA Adapter** (`rank = 16`) | `training/artifacts/rtl-output-lora.gguf` | **2.490.368** (~2,49M) | 4,98 MB | KL-anchored LoRA ép chuẩn Verilog-2001, reset & `<\|im_end\|>` |
| **Bilingual Semantic RAG** (`SVD-96`) | `training/artifacts/semantic_rag_vecs.bin` | **579.744** (~0,58M) | 2,32 MB | Nhúng ngữ nghĩa song ngữ Việt–Anh chạy `< 5 ms` không cần GPU |

### 2.2. Kho tri thức & Dữ liệu huấn luyện đã qua EDA Oracle
- **Kho RAG `knowledge_base/hardware_db.json`**: **1.540 thiết kế chuẩn IEEE 1364-2001** (tổng hợp và lọc sạch từ *NVIDIA VerilogEval v2*, *OpenRTLSet Permissive Verified*, *HKUST RTLCoder-12k*, *RTLLM* và bộ lõi tiếng Việt).
  - **100%** biên dịch sạch qua `iverilog -g2005`, khử trùng lặp cấu trúc bằng `code_sha256`.
  - **100%** có đặc tả song ngữ Việt–Anh (`spec_vi` + `spec`) và nhãn cấu trúc (`is_sequential`, `clock_edge`, `reset_type`, `ppa`).
- **Tập huấn luyện `training/data/`**: **3.646 thiết kế** (`3.208` train / `438` test giữ riêng độ rộng `7, 13, 23, 40 bit`), phủ 35 phép toán số học/bit và các họ tuần tự (Modulo Counter, Up/Down Counter, Serial Bit-1 Counter, Parallel Popcount, Async Active-Low Reset, SIPO Shift Register, Moore Sequence Detector FSM), **100% vượt qua testbench mô phỏng**.

---

## 3. Kết Quả Kiểm Nghiệm Thực Tế

| Hạng mục đánh giá | Kết quả |
| :--- | :--- |
| **Độ chính xác token trên tập giữ riêng** (`2.212` ứng viên từ vựng) | **95,06%** (`NLL: 0.587 → 0.175`, `unseen_test_tokens = 0`) |
| **Sinh mạch lần đầu không sửa lỗi (`eval_generation.py --rag`)** | Base: `3/6 (50,0%)` · **Adapter LoRA + RAG: `5/6 (83,3%)`** |
| **Bộ kiểm thử tự động (`agent/test_*.py`)** | **22/22 unit tests PASS** |
| **End-to-End Quartus II — `BitCounter` (Tổ hợp đếm bit 1 song song 8-bit)** | **PASS Lượt 1** (`26,9s`) · `12 LEs`, `0 FFs`, `12 Pins` |
| **End-to-End Quartus II — `bo_dem_mod12` (Tuần tự `50 MHz`)** | **PASS Lượt 1** · `7 LEs`, `4 FFs`, `Slack +0.215 ns`, `Fmax 576.04 MHz` |

---

## 4. Phạm Vi Hỗ Trợ & Giới Hạn Độ Phức Tạp

Hệ thống thiết kế **1 module Verilog-2001 đơn lẻ** (tổ hợp hoặc 1 miền xung nhịp, tối đa `64` cổng vào/ra, độ rộng bus tới `256 bit`):

| Cấp độ | Họ mạch tiêu biểu | Trạng thái hỗ trợ |
| :--- | :--- | :--- |
| **Cấp 1 — Tối ưu** | Cổng logic, MUX/DEMUX, Priority Encoder, Popcount, Cộng/Trừ bão hòa, ALU, Gray/BCD; Counter (Modulo, Up/Down, Gray, Ring, Serial), Shift Reg, Edge Detector, PWM | Hoạt động ổn định, thường PASS ngay Lượt 1. |
| **Cấp 2 — Trung bình** | FSM `3–8` trạng thái (Phát hiện chuỗi `1011`, Máy bán hàng, Đèn giao thông, Khóa số), Sync FIFO nhỏ, Single-port RAM | Cần viết đủ 5 thông tin theo [README_PROMPT.md](README_PROMPT.md) hoặc duyệt trước bằng `--plan-only`. |
| **Cấp 3 — Chạm ngưỡng** | UART TX/RX, SPI, I2C, Bộ nhân/chia đa chu kỳ, Debouncer hàng triệu chu kỳ | Cần cấp testbench độc lập bằng cờ `--tb` (do vượt khung 20 chu kỳ của JSON contract). |
| **Cấp 4 — Ngoài phạm vi 1 khối** | Async FIFO 2 clock, CPU/RISC-V pipeline, DMA, AI Accelerator, SoC | Tách nhỏ thành từng module Cấp 1–2 rồi ghép dây bằng sơ đồ `.bdf` trong Quartus II. |

---

## 5. Cài Đặt & Sử Dụng Nhanh

### 5.1. Yêu cầu môi trường
- **Python 3.10+** (chạy suy luận chỉ cần thư viện chuẩn Python; huấn luyện cần `pip install -r requirements.txt`).
- **Icarus Verilog** (`iverilog`, `vvp`) hoặc ModelSim nằm trong `PATH` (hoặc `../.eda-tools/mingw64/bin`).
- **Altera Quartus II 13.0sp1** (mặc định tổng hợp cho FPGA Cyclone II `EP2C35F672C6`).
- **Model local**: Tải [Qwen2.5-Coder-7B-Instruct Q4_K_M GGUF](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF) đặt tại `%LOCALAPPDATA%\TKLLS\models\qwen2.5-coder-7b-instruct-q4_k_m.gguf` và `llama-server.exe` trong `PATH` (hoặc `../.eda-tools/llama/`). Có thể thay đổi đường dẫn qua biến môi trường `QWEN_GGUF` và `LLAMA_SERVER`.

### 5.2. Chạy tạo mạch tương tác
Mở trực tiếp **`TaoMach.cmd`** (tự động kích hoạt adapter `rtl-output-lora.gguf`) và gõ yêu cầu tiếng Việt, hoặc chạy từ PowerShell:

```powershell
python agent/run_spec2rtl.py design --mode qwen-rag --adapter training/artifacts/rtl-output-lora.gguf --prompt "Tạo module dem_len_xuong_4bit tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa q 4 bit về 0, en=0 giữ nguyên, en=1 đếm tăng khi up=1 và giảm khi up=0."
```

Các tùy chọn hữu ích:
- `--plan-only`: Dừng sau khi lập `contract.json` để xem/chỉnh trước, rồi chạy lại với `--contract <đường-dẫn>`.
- `--tb <file.v> --tb-top <tên_tb>`: Dùng testbench độc lập riêng (in `SPEC2RTL_PASS` / `SPEC2RTL_FAIL`).
- `--project-only`: Xuất project Quartus sau khi mô phỏng đạt, bỏ qua bước full compile.
- `--mode api-rag --ask-key`: Chạy bằng OpenAI API thay cho Qwen cục bộ.

### 5.3. Kiểm tra mạch trong Quartus II
Sau khi hoàn tất, mở thư mục `model_runs/design-.../quartus/`:
1. Nhấp đúp **`<ten_module>.qpf`** để mở project trong Quartus II.
2. Mở **`Waveform.vwf`** → chọn `Simulation → Run Functional Simulation` để kiểm chứng dạng sóng Input/Output.
3. Chọn `Tools → Netlist Viewers → RTL Viewer` hoặc mở **`sch_<ten_module>.bdf`** để xem sơ đồ mạch tổng hợp.

---

## 6. Tái Lập Pipeline Dữ Liệu & Huấn Luyện

```powershell
pip install -r requirements.txt

# 1. Truy xuất dữ liệu mở, chuẩn hóa Verilog-2001 & lọc qua Icarus/Quartus
python training/curate_verilogdb.py

# 2. Sinh và mô phỏng bộ corpus mở rộng (3.646 thiết kế)
python training/build_corpus.py

# 3. Khớp bộ chỉ mục họ mạch & mô hình RAG ngữ nghĩa song ngữ SVD-96
python agent/trained_examples.py
python training/train_semantic_rag.py

# 4. Huấn luyện lại KL-Anchored Output LoRA (rank 16)
python training/train_output_lora.py --per-group 2 --rank 16

# 5. Đánh giá sinh mạch giữ riêng & chạy toàn bộ unit tests
python training/eval_generation.py --rag
python -m unittest discover -s agent -p "test_*.py"

# 6. Thu hoạch thêm mẫu đã kiểm chứng từ lịch sử chạy vào VerilogDB
python agent/flywheel.py harvest
```

---

## 7. Cấu Trúc Thư Mục

```text
├── TaoMach.cmd                    # Trình khởi chạy nhanh trên Windows (tự nạp LoRA)
├── README_PROMPT.md               # Quy chuẩn viết Prompt không mơ hồ, không xung đột
├── requirements.txt               # Gói Python phục vụ pipeline huấn luyện & truy xuất dữ liệu
├── agent/                         # Lõi hệ thống tác tử Spec2RTL & Quartus EDA
│   ├── run_spec2rtl.py            # Điểm vào CLI chính
│   ├── design.py                  # Luồng NL → Contract → RTL → Quartus → Flywheel
│   ├── design_contract.py         # Validator hợp đồng, Temporal Check & AST Math Oracle
│   ├── model_flow.py              # RAG, Inference, Simulation, Quartus PPA/STA Guard
│   ├── local_api.py               # Quản lý llama-server loopback + nhiệt độ sửa lỗi động
│   ├── knowledge_matcher.py       # Hybrid Semantic RAG (SVD-96 + BM25 + Structural Filter)
│   ├── trained_examples.py        # Bộ khớp nguyên mẫu 43 họ mạch tiếng Việt
│   ├── verilog_linter.py          # Kiểm tra tĩnh Latch, Function/End, SV→Verilog-2001
│   ├── bdf_generator.py           # Sinh Symbol (.bsf) & Schematic (.bdf) cho Quartus II
│   ├── vwf_generator.py           # Sinh dạng sóng (.vwf) từ mô phỏng VCD
│   ├── port_auditor.py            # Đối soát tính toàn vẹn cổng Spec ≡ RTL ≡ BSF ≡ BDF
│   ├── synthesis_profiler.py      # Đo tài nguyên FPGA (LEs, FFs, Pins, Memory, DSP)
│   ├── flywheel.py                # Data Flywheel thu hoạch mẫu pass & cặp sửa lỗi VeriPrefer
│   └── test_*.py                  # Bộ 22 bài kiểm thử hồi quy tự động
├── knowledge_base/                # Kho VerilogDB (1.540 mẫu sạch song ngữ + reflection_db)
├── training/                      # Pipeline lấy dữ liệu HF, sinh corpus, train SVD/LoRA & eval
└── benchmarks/                    # Bộ đề & testbench đối chứng (VerilogEval, RTLLM, VeriPrefer)
```
