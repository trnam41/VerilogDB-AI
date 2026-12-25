# VerilogDB-AI — Hệ Thống AI Sinh Vi Mạch Số Từ Ngôn Ngữ Tự Nhiên Sang Quartus II

**VerilogDB-AI** là hệ thống tác tử AI thiết kế vi mạch số (Autonomous Spec-to-RTL & Quartus Pipeline) có khả năng đọc yêu cầu thiết kế bằng **tiếng Việt hoặc tiếng Anh**, tự động lập hợp đồng kiểm thử, sinh mã **Verilog-2001 synthesizable**, mô phỏng kiểm chứng vòng kín và xuất hoàn chỉnh dự án **Altera Quartus II** (`.qpf`, `.qsf`, `.sdc`, `.bsf`, `.bdf`, `.vwf`, `.sof`).

> Xem hướng dẫn viết yêu cầu không mơ hồ, không xung đột tại **[README_PROMPT.md](README_PROMPT.md)**.

---

## 1. Kiến Trúc Hệ Thống

```mermaid
flowchart LR
    A["Yêu cầu Tự nhiên<br/>(Tiếng Việt / Anh)"] --> B["1. Contract Planner<br/>& AST Math Oracle<br/>(design.py, design_contract.py)"]
    B --> C["2. Bilingual Semantic RAG<br/>SVD-96 + Structural Filter<br/>(knowledge_matcher.py)"]
    C --> D["3. Qwen2.5-Coder-14B / 7B<br/>+ Full-Layer LoRA & ORPO<br/>(local_api.py)"]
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

### 2.1. Quy mô mô hình (Hỗ trợ 14B Offline / GPU Lab & Fallback 7B)
| Thành phần | Tệp | Số tham số | Dung lượng | Vai trò |
| :--- | :--- | ---: | :---: | :--- |
| **Base LLM 14B (Ưu tiên)** (`Qwen2.5-Coder-14B-Instruct`) | `qwen2.5-coder-14b-instruct-q4_k_m.gguf` *(hoặc `IQ4_XS`)* | **~14,77B** | 8,57 GB *(hoặc 8,12 GB)* | Hiểu đặc tả Việt–Anh, lập JSON contract & sinh RTL phức tạp |
| **14B ORPO LoRA Adapter** (`rank = 32`, BF16 → ORPO `vvp`) | `training/artifacts/rtl14b-kb4-orpo-lora.gguf` | **~137M** | 262,5 MB | Full-layer LoRA + EDA Rejection Sampling ORPO (`kb4_orpo`) |
| **14B Repair LoRA Adapter** *(Lab Server)* | `outputs/kb3_lora_repair/adapter` | **~68,8M** | — | Chuyên sửa lỗi cú pháp, linter & mô phỏng (`kb3_lora_repair`) |
| **Base LLM 7B (Fallback nhẹ)** (`Qwen2.5-Coder-7B-Instruct`) | `qwen2.5-coder-7b-instruct-q4_k_m.gguf` | **7.615.616.512** (~7,62B) | 4,68 GB *(tải rời)* | Chạy nhanh hơn trên máy giới hạn RAM/VRAM |
| **7B Output LoRA Adapter** (`rank = 32`) | `training/artifacts/rtl-output-lora.gguf` | **4.980.736** (~4,98M) | 9,96 MB | Adapter đầu ra tương thích với Base 7B |
| **Bilingual Semantic RAG** (`SVD-96`) | `training/artifacts/semantic_rag_vecs.bin` | **883.776** (~0,88M) | 3,54 MB | Nhúng ngữ nghĩa song ngữ Việt–Anh (`vocab = 5.500`), chạy `< 5 ms` |

### 2.2. Kho tri thức & Dữ liệu huấn luyện đã qua EDA Oracle
- **Kho RAG `knowledge_base/hardware_db.json`**: **3.711 thiết kế chuẩn IEEE 1364-2001** (tổng hợp, chưng cất và lọc sạch từ *Gemini Teacher Distillation (`VerilogDB arXiv:2507.13369` + 112 bài thực hành FPGA tiếng Việt)*, *Dataset-1000-Clean*, *NVIDIA VerilogEval v2*, *OpenRTLSet Permissive Verified*, *HKUST RTLCoder-12k*, *RTLLM* và *Data Flywheel*).
  - **100%** biên dịch sạch qua `iverilog -g2005`, khử trùng lặp cấu trúc bằng `code_sha256`.
  - **100%** có đặc tả song ngữ Việt–Anh (`spec_vi` + `spec`) và nhãn cấu trúc (`is_sequential`, `clock_edge`, `reset_type`, `ppa`).
- **Tập huấn luyện 7B (`training/data/`)**: **3.651 thiết kế tham số hóa** (`3.212` train / `439` test giữ riêng độ rộng `7, 13, 23, 40 bit`) kết hợp **102 mẫu `dataset_1000_clean`** và **172 mẫu chưng cất từ Teacher** (`147` train / `25` val giữ riêng), **100% vượt qua kiểm chứng EDA**.
- **Tập huấn luyện đa kịch bản 14B (`lab_training/prepared/`)**: **4.656 mẫu SFT** (`1.715` Stage 1 dễ + `3.091` Stage 2 khó kèm RAG-augmented, tách `150` mẫu validation), **76 mạch benchmark giữ riêng** (Zero-Leakage, chặn `464` hash trùng), **109 cặp on-policy ORPO** và **130 mẫu Repair SFT**.

---

## 3. Kết Quả Kiểm Nghiệm Thực Tế

| Hạng mục đánh giá | Kết quả |
| :--- | :--- |
| **14B — Benchmark 76 mạch giữ riêng (1-shot không RAG, Zero-Leakage)** | **Compile / Lint / CleanFmt: `100%` (`76/76`)** · **FuncPass@1 (`vvp`): `55,38% (36/65) → 78,46% (51/65)`** · **OverallPass: `80,26%`** |
| **14B — Bộ 10 mạch thực tế Cấp 1–3 trên GPU Lab (`kb4_orpo` + `kb3_lora_repair`)** | **Pass@1: `6/10 (60%)`** · **Pass@3 (Closed-Loop): `8/10 (80%)`** (`100%` Cấp 1–2) · Tốc độ trung bình **`13,2s/mạch`** (`22,56 tok/s`) |
| **7B — Độ chính xác token trên tập tham số giữ riêng** (`2.662` ứng viên, `7.753` token test) | **99,50%** (`NLL: 0.618 → 0.039`, `unseen_test_tokens = 0`) |
| **7B — Độ chính xác trên tập chưng cất Teacher giữ riêng** (`25` mạch mới, `4.170` token) | **95,68%** (`NLL: 0.237 → 0.174`, giảm **26,9%** NLL so với Base) |
| **7B — Sinh mạch lần đầu không sửa lỗi (`eval_generation.py --rag`)** | Base: `2/6 (33,3%)` · **Adapter LoRA + RAG: `5/6 (83,3%)`** |
| **Bộ kiểm thử hồi quy & biên (`agent/test_*.py`)** | **53/53 unit tests PASS** |
| **End-to-End Quartus II — `dem_bit1_8bit` (Tổ hợp đếm bit 1 song song 8-bit)** | **PASS Lượt 1** · `12 LEs`, `0 FFs`, `12 Pins` |
| **End-to-End Quartus II — `may_ban_nuoc` / `uart_tx_8bit` (`50 MHz`)** | **PASS End-to-End** · Tổng hợp sạch `.qpf`, `.bsf`, `.bdf`, `.vwf` + TimeQuest STA |

---

## 4. Phạm Vi Hỗ Trợ & Cơ Chế Dự Phòng 2 Tầng

Hệ thống thiết kế **1 module Verilog-2001 đơn lẻ** (tổ hợp hoặc 1 miền xung nhịp, tối đa `64` cổng vào/ra, độ rộng bus tới `256 bit`) với cơ chế kiểm chứng tự thích nghi 2 tầng (`contract_vectors` chính xác từng chu kỳ + dự phòng tự động `smoke_vectors` chống treo/nhiễu `X/Z` cho mạch dài chu kỳ):

| Cấp độ | Họ mạch tiêu biểu | Trạng thái hỗ trợ |
| :--- | :--- | :--- |
| **Cấp 1 — Tối ưu** | Cổng logic, MUX/DEMUX, Decoder, Priority Encoder, Popcount, Cộng/Trừ bão hòa, ALU, Gray/BCD, LED 7 đoạn; Counter (Modulo, Up/Down, Gray, Ring, Serial), Shift Reg, Edge Detector, PWM | Hoạt động ổn định với AST/Sequential Oracle tự động chuẩn hóa vector kiểm thử. |
| **Cấp 2 — Trung bình** | FSM `3–8` trạng thái (Phát hiện chuỗi `1011`, Máy bán hàng, Đèn giao thông, Khóa số), Sync FIFO, LIFO Stack, Register File, Single-port RAM | Tự động chạy qua Oracle FSM hoặc dự phòng `smoke_vectors` + tổng hợp Quartus II. |
| **Cấp 3 — Giao thức & Đa chu kỳ** | UART TX/RX (8-N-1 1-bit/clock hoặc chia baud), SPI Master, Debouncer đa chu kỳ, Bộ chia tần số lớn | Hỗ trợ trực tiếp (Oracle 8-N-1 cho bit-clock; tự chuyển sang `smoke_vectors` khi chu kỳ chia > 20 hoặc nhận testbench riêng qua `--tb`). |
| **Cấp 4 — Ngoài phạm vi 1 khối** | Async FIFO 2 clock độc lập, CPU/RISC-V pipeline đa tầng, DMA, AI Accelerator, SoC | Tách nhỏ thành từng module Cấp 1–3 rồi ghép dây bằng sơ đồ `.bdf` trong Quartus II. |

**Hiểu đề và nhãn kết quả trên web:**
- Mặc định web dừng sau bước lập đặc tả để người dùng xem cổng, clock, loại mạch và vài ca kiểm thử, rồi bấm *Đúng, sinh mạch* hoặc *Lập lại đặc tả* (API: `review: true`, sau đó gửi `job_id` để duyệt).
- Đặc tả mâu thuẫn với đề (đề tuần tự mà thiếu clock, đề tổ hợp mà có clock, FIFO thiếu cổng ghi/đọc) bị yêu cầu lập lại.
- Giá trị mong đợi luôn do Python tính ra, không dùng bảng do model tự viết. `PASS` chỉ dành cho mạch đã qua các giá trị này và, với mạch `start`/`done`, đúng số chu kỳ đề ghi (lệch tối đa 1); các trường hợp còn lại hiện `CHƯA KIỂM CHỨNG`.

---

## 5. Cài Đặt & Sử Dụng Nhanh

### 5.1. Yêu cầu môi trường
- **Python 3.10+** (chạy suy luận chỉ cần thư viện chuẩn Python; huấn luyện cần `pip install -r requirements.txt`).
- **Icarus Verilog** (`iverilog`, `vvp`) hoặc ModelSim nằm trong `PATH` (hoặc `../.eda-tools/mingw64/bin`).
- **Altera Quartus II 13.0sp1** (mặc định tổng hợp cho FPGA Cyclone II `EP2C35F672C6`).
- **Model local**: Đặt [Qwen2.5-Coder-14B-Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-Coder-14B-Instruct-GGUF) (`qwen2.5-coder-14b-instruct-q4_k_m.gguf` hoặc `IQ4_XS`) hoặc [Qwen2.5-Coder-7B-Instruct Q4_K_M GGUF](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF) tại `D:\verilogDB\models\` (hoặc `%LOCALAPPDATA%\TKLLS\models\`) và `llama-server.exe` trong `PATH` (hoặc `../.eda-tools/llama/`).
  - Các biến môi trường tùy chỉnh: `QWEN_GGUF` (đường dẫn file GGUF), `LLAMA_SERVER`, `TKLLS_GPU_LAYERS` (mặc định `10` cho 14B trên GPU 4 GB VRAM kèm KV-cache `q8_0`), `TKLLS_RTL_LORA`, hoặc `TKLLS_REMOTE_URL` (kết nối thẳng tới server GPU Lab `serve_lab_api.py` / `vLLM`). Khi server là vLLM, mỗi lượt sửa lỗi chạy đua 3 ứng viên song song; đổi số lượng bằng `TKLLS_PARALLEL` (1–6, `1` là tắt).

### 5.2. Chạy tạo mạch tương tác
Mở trực tiếp **`TaoMach.cmd`** (tự động chọn model 14B trong `D:\verilogDB\models\` kèm adapter `rtl14b-kb4-orpo-lora.gguf`, hoặc fallback sang 7B) và gõ yêu cầu tiếng Việt, hoặc chạy từ PowerShell:

```powershell
python agent/run_spec2rtl.py design --mode qwen-rag --prompt "Tạo module dem_len_xuong_4bit tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 đưa q 4 bit về 0, en=0 giữ nguyên, en=1 đếm tăng khi up=1 và giảm khi up=0."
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

# 1. Truy xuất dữ liệu mở, tích hợp dataset_1000_clean & dataset_teacher_distilled
python training/curate_verilogdb.py
python training/ingest_clean_1000.py
python training/ingest_teacher_distilled.py

# 2. Sinh và mô phỏng bộ corpus mở rộng (3.651 thiết kế)
python training/build_corpus.py

# 3. Khớp bộ chỉ mục họ mạch & mô hình RAG ngữ nghĩa song ngữ SVD-96
python agent/trained_examples.py
python training/train_semantic_rag.py

# 4. Huấn luyện chưng cất KL-Anchored Output LoRA (rank 32)
python training/train_output_lora.py --per-group 2 --rank 32

# 5. Đánh giá sinh mạch giữ riêng & chạy toàn bộ 48 unit tests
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
│   ├── design.py                  # Luồng NL → Contract / Smoke Fallback → RTL → Quartus → Flywheel
│   ├── design_contract.py         # Validator hợp đồng, Temporal/UART/FSM Oracle & Smoke Bench
│   ├── model_flow.py              # RAG, Inference, Simulation, Quartus PPA/STA Guard
│   ├── local_api.py               # Quản lý llama-server loopback + nhiệt độ & adapter_scale động
│   ├── knowledge_matcher.py       # Hybrid Semantic RAG (SVD-96 + BM25 + Structural Filter)
│   ├── trained_examples.py        # Bộ khớp nguyên mẫu 44 họ mạch tiếng Việt
│   ├── verilog_linter.py          # Kiểm tra tĩnh Latch, Function/End, SV→Verilog-2001
│   ├── bdf_generator.py           # Sinh Symbol (.bsf) & Schematic (.bdf) cho Quartus II
│   ├── vwf_generator.py           # Sinh dạng sóng (.vwf) từ mô phỏng VCD
│   ├── port_auditor.py            # Đối soát tính toàn vẹn cổng Spec ≡ RTL ≡ BSF ≡ BDF
│   ├── synthesis_profiler.py      # Đo tài nguyên FPGA (LEs, FFs, Pins, Memory, DSP)
│   ├── flywheel.py                # Data Flywheel thu hoạch mẫu pass & cặp sửa lỗi VeriPrefer
│   └── test_*.py                  # Bộ 53 bài kiểm thử hồi quy & kịch bản biên tự động
├── knowledge_base/                # Kho VerilogDB (3.711 mẫu sạch song ngữ + reflection_db)
├── training/                      # Pipeline lấy dữ liệu HF, sinh corpus, train 7B SVD/LoRA & eval
├── lab_training/                  # Pipeline 14B trên GPU Lab (Zero-Leakage, SFT, ORPO, GRPO, Eval vvp, API Server)
└── benchmarks/                    # Bộ đề & testbench đối chứng (VerilogEval, RTLLM, VeriPrefer)
```
