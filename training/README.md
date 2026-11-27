# Huấn luyện Qwen sinh RTL tiếng Việt

## Dùng ngay

Từ thư mục `D:\verilogDB\TKLLS`, chạy lệnh sau trong PowerShell để sinh mạch với Qwen, tra cứu mẫu và adapter đã huấn luyện trên máy.

```powershell
python agent/run_spec2rtl.py design --mode qwen-rag --adapter training/artifacts/rtl-output-lora.gguf --prompt "Tạo module cong_bao_hoa. Hai cổng vào a, b không dấu 7 bit. Ngõ ra y 7 bit bằng tổng a và b, nếu tổng vượt 127 thì y bằng 127. Mạch tổ hợp."
```

Để dùng cửa sổ nhập yêu cầu tương tác với cùng cấu hình, chạy hai dòng sau trong cùng cửa sổ PowerShell.

```powershell
$env:TKLLS_RTL_LORA = (Resolve-Path training/artifacts/rtl-output-lora.gguf).Path
.\TaoMach.cmd
```

Có thể chỉ mô tả hành vi khi giao diện còn linh hoạt. Khi nối vào thiết kế có sẵn, hãy ghi tên và độ rộng cổng. Với mạch tuần tự, ghi cạnh clock, điều kiện reset và khi nào giữ giá trị. Hai prompt “đếm số bit 1 trên bus 8 bit cùng lúc” và “đếm tích lũy, mỗi cạnh lên nhận một bit” mô tả hai mạch khác nhau. Xem thêm [hướng dẫn viết prompt](../README_PROMPT.md).

## Dữ liệu và phạm vi

[Bộ sinh dữ liệu](build_corpus.py) tạo 35 phép xử lý số không dấu và thao tác bit. Ví dụ gồm cộng bão hòa, hiệu tuyệt đối, dịch và quay bit, chuyển mã Gray, parity, kiểm tra one-hot và tính bit nhớ. Mỗi phép có 34 độ rộng từ 2 đến 32 bit cùng 40, 48, 64 bit. Mỗi độ rộng có ba cách xuất kết quả gồm tổ hợp, thanh ghi, và thanh ghi có enable. Hai dạng thanh ghi dùng reset đồng bộ mức cao.

| Phần hệ thống | Số thiết kế | Cách sử dụng |
|---|---:|---|
| Dữ liệu [train](data/train.jsonl) | 3.150 | Học bộ tra cứu từ khóa tiếng Việt theo họ mạch, chọn ví dụ theo độ rộng và kiểu thanh ghi |
| Dữ liệu [test](data/test.jsonl) | 420 | Giữ riêng toàn bộ thiết kế có độ rộng 7, 13, 23 và 40 bit |
| Adapter Qwen hạng 8 | 105 từ tập train | Một thiết kế cho mỗi cặp phép xử lý và cách xuất kết quả, 6.564 token RTL |
| Đánh giá dự đoán token | 105 từ tập test | Dùng cùng các họ mạch với độ rộng giữ riêng, 6.567 token RTL |

Mỗi RTL tham chiếu đã được Icarus Verilog mô phỏng với 19 tổ hợp đầu vào, bao gồm các giá trị biên và các giá trị giả ngẫu nhiên có thể tái lập. Với các thanh ghi, testbench còn kiểm tra trước và sau cạnh clock. Phép so sánh dựa trên hàm số nguyên Python. Kiểm thử dữ liệu này chưa đánh giá timing hay tài nguyên FPGA.

Adapter chỉ cập nhật phép chiếu đầu ra của Qwen2.5-Coder-7B-Instruct Q4_K_M. Trong phép đo được cung cấp token đúng ở các bước trước và chọn token kế tiếp trong 89 ứng viên, độ chính xác tăng từ 83,87% lên 96,54%. Đây là phép đo mức token. Để đánh giá mạch hoàn chỉnh, dùng kết quả mô phỏng ở mục dưới. [Chỉ số huấn luyện](artifacts/metrics.json)

## Tái lập

Cấu hình đã chạy dùng llama.cpp với Vulkan, 18 lớp trên GPU, Icarus Verilog, Python và hai gói NumPy, gguf. Lệnh dưới dùng môi trường Python ở thư mục cha của TKLLS. Nếu mô hình GGUF nằm ở vị trí khác, đặt biến môi trường `QWEN_GGUF` thành đường dẫn đến tệp.

```powershell
..\.venv\Scripts\python.exe -m pip install numpy==2.5.5 gguf==0.19.0
python training/build_corpus.py
python agent/trained_examples.py
..\.venv\Scripts\python.exe training/train_output_lora.py --per-group 1
python training/eval_generation.py
python training/eval_generation.py --rag
```

`--per-group` nhận số từ 1 đến 30. Ví dụ, `--per-group 3 --out training/artifacts/lora-315` huấn luyện adapter mới trên 315 thiết kế và lưu riêng. Số càng lớn càng cần nhiều thời gian trích xuất đặc trưng và RAM. Tên module trong prompt huấn luyện và đánh giá được đổi thành `unit` để tránh gợi ý phép toán qua tên.

## Kiểm thử sinh mạch

[Chương trình đánh giá](eval_generation.py) yêu cầu Qwen sinh RTL ngay lần đầu cho sáu đề giữ riêng, với cùng prompt và testbench khi bật và tắt adapter. Chạy với `--rag` để thêm ví dụ tra cứu vào prompt. Xem [kết quả sinh trực tiếp](artifacts/generation/summary.json) và [kết quả khi tra cứu mẫu](artifacts/generation-rag/summary.json). Mỗi thư mục kết quả trên máy còn chứa RTL và log mô phỏng cho từng bài. Sáu đề này đo việc thay đổi độ rộng trong các họ đã học. Hiệu quả trên CPU, FIFO, UART hoặc cách diễn đạt hoàn toàn mới cần được đánh giá riêng.
