# Quy Chuẩn Viết Prompt Thiết Kế Vi Mạch Số (Không Mơ Hồ, Không Xung Đột)

Tài liệu này hướng dẫn cách diễn đạt yêu cầu thiết kế bằng ngôn ngữ tự nhiên (Tiếng Việt hoặc Tiếng Anh) khi sử dụng **TaoMach.cmd** hoặc lệnh `python agent/run_spec2rtl.py design`, giúp hệ thống AI lập đặc tả (`contract.json`), tạo Testbench chuẩn toán học và tổng hợp mạch sang **Altera Quartus II** chính xác ngay lần đầu.

---

## 1. Checklist 5 Thông Tin Cốt Lõi Cần Có Trong Một Prompt

Một đặc tả phần cứng không mơ hồ chỉ cần gói gọn trong **2–4 câu**, trả lời rõ **5 câu hỏi** sau:

| STT | Thành phần | Câu hỏi cần làm rõ | Ví dụ viết chuẩn |
| :---: | :--- | :--- | :--- |
| **1** | **Bản chất thời gian**<br/>*(Tổ hợp hay Tuần tự)* | Mạch cập nhật ngõ ra **ngay lập tức** khi ngõ vào đổi, hay chỉ cập nhật tại **cạnh xung nhịp**? | • *Tổ hợp*: `"Mạch tổ hợp (không dùng clock/reset), cập nhật ngay."`<br/>• *Tuần tự*: `"Hoạt động tại cạnh lên xung nhịp clk 50 MHz."` |
| **2** | **Giao diện & Độ rộng bit**<br/>*(Nối tiếp hay Song song)* | Dữ liệu đưa vào **cùng lúc trên một bus** hay **từng bit qua nhiều chu kỳ**? Bao nhiêu bit? Có dấu hay không dấu? | • `"Ngõ vào song song din 8 bit không dấu, ngõ ra count 4 bit."`<br/>• `"Hai ngõ vào a, b có dấu bù hai 8 bit, ngõ ra sum 8 bit."` |
| **3** | **Khởi tạo & Ưu tiên**<br/>*(Chỉ cho mạch Tuần tự)* | Reset là **đồng bộ** (chờ cạnh clock) hay **bất đồng bộ** (tức thời)? Tích cực mức **cao (`1`)** hay **thấp (`0`)**? Ưu tiên ai cao hơn (`rst > load > en`)? | • `"Reset đồng bộ rst mức cao ưu tiên cao nhất đưa count về 0; khi en=0 giữ nguyên giá trị."`<br/>• `"Reset bất đồng bộ tích cực thấp rst_n xóa q về 0 ngay lập tức."` |
| **4** | **Hành vi ở biên / Tràn số**<br/>*(Boundary & Default)* | Khi chạm ngưỡng cực đại/cực tiểu hoặc gặp tổ hợp điều khiển còn lại thì mạch làm gì? | • *Quay vòng*: `"Đếm từ 0 đến 9 rồi quay về 0."`<br/>• *Bão hòa*: `"Nếu tổng vượt 127 thì giữ ở 127."`<br/>• *Mặc định*: `"Các mã op còn lại xuất result = 0."` |
| **5** | **Ví dụ kiểm chứng**<br/>*(1–2 ca mẫu Neo toán học)* | Một cặp `Input → Output` cụ thể giúp khóa chặt công thức, loại bỏ hoàn toàn cách hiểu nước đôi. | • `"Ví dụ: din = 8'b1011_0001 thì count = 4; din = 8'hFF thì count = 8."` |

> **Lưu ý về đặt tên cổng:** Bạn **không bắt buộc** phải tự đặt tên từng chân tín hiệu nếu chưa có sơ đồ cố định — hệ thống sẽ tự chọn tên chuẩn (`din`, `clk`, `rst`, `en`, `count`, `y`...). Chỉ cần ghi rõ tên chân khi bạn muốn nối khớp vào một sơ đồ `.bdf` hoặc Testbench có sẵn.

---

## 2. Sáu Xung Đột & Mơ Hồ Kinh Điển Cần Tránh

Khi prompt rơi vào một trong 6 lỗi dưới đây, mô hình lập kế hoạch dễ tạo hợp đồng tự mâu thuẫn hoặc Testbench sai thực tế vật lý:

### ❌ Lỗi 1: Trộn lẫn khái niệm *Tổ hợp (Combinational)* và *Tuần tự (Sequential)*
- **Xung đột**: *"Tạo mạch tổ hợp đếm bit 1 song song, có reset về 0 và xử lý trong 1 chu kỳ."*
  *(Mạch thuần tổ hợp không có phần tử nhớ Flip-Flop nên không có khái niệm chu kỳ clock hay trạng thái lưu để reset).*
- **Cách viết đúng**:
  - Nếu muốn **mạch tổ hợp**: *"Tạo mạch tổ hợp đếm số bit 1 song song trong từ din 8 bit, ngõ ra count 4 bit cập nhật ngay (không có clock, không có reset)."*
  - Nếu muốn **mạch có chốt thanh ghi ngõ ra**: *"Tại mỗi cạnh lên clk, đếm số bit 1 của bus din 8 bit rồi chốt vào thanh ghi ngõ ra count 4 bit; reset đồng bộ rst=1 xóa count về 0."*

### ❌ Lỗi 2: Mơ hồ giữa *Xử lý Song song (Parallel)* và *Tích lũy Nối tiếp (Serial)*
Cùng cụm từ *"đếm số bit 1 được nhập vào"* có hai bản chất phần cứng hoàn toàn khác nhau:

| Ý định thực sự | Bản chất phần cứng | Prompt chuẩn nên dùng |
| :--- | :--- | :--- |
| **Đếm trong một từ dữ liệu (Parallel Popcount)** | **Mạch tổ hợp** cộng các bit của một bus tại cùng thời điểm | `"Tạo mạch tổ hợp đếm số lượng bit 1 song song trong ngõ vào din 8 bit. Ngõ ra count 4 bit không dấu (từ 0 đến 8)."` |
| **Đếm tích lũy theo thời gian (Serial Bit Counter)** | **Mạch tuần tự** dùng bộ đếm tăng mỗi khi gặp `din = 1` ở cạnh clock | `"Tạo mạch đếm tích lũy nối tiếp theo cạnh lên clk. Reset đồng bộ rst=1 đưa count 8 bit về 0. Nếu din=1 thì tăng count thêm 1, nếu din=0 giữ nguyên; sau 255 quay về 0."` |

### ❌ Lỗi 3: Độ rộng ngõ ra không đủ chứa giá trị biên (Bit-Width Overflow)
- **Xung đột**: *"Đếm số bit 1 trong từ 8 bit, ngõ ra 3 bit."*
  *(Từ 8 bit khi bằng `8'b1111_1111` có tới **8** bit `1`. Ngõ ra 3 bit chỉ biểu diễn được `0..7`, dẫn tới `8` bị tràn thành `0`!).*
- **Quy tắc nhẩm nhanh độ rộng**:
  - Đếm số bit 1 của bus $N$ bit (giá trị `0..N`): cần $\lfloor \log_2(N) \rfloor + 1$ bit (VD: bus `8 bit` → ngõ ra **`4 bit`**; bus `16 bit` → ngõ ra **`5 bit`**).
  - Bộ đếm Modulo $M$ (`0 .. M-1`): cần $\lceil \log_2(M) \rceil$ bit (VD: đếm `0..9` hoặc `0..11` → **`4 bit`**; đếm `0..59` → **`6 bit`**).

### ❌ Lỗi 4: Mâu thuẫn giữa *Reset đồng bộ* và *Tác động tức thời*
- **Xung đột**: *"Dùng reset đồng bộ rst, khi rst=1 ngõ ra về 0 ngay lập tức không cần chờ cạnh clock."*
- **Cách viết đúng**:
  - Chờ cạnh clock mới xóa: ghi rõ **`reset đồng bộ`** (*synchronous reset*).
  - Xóa ngay lập tức bất kể clock: ghi rõ **`reset bất đồng bộ`** (*asynchronous reset*, kèm mức kích hoạt như `tích cực cao rst=1` hoặc `tích cực thấp rst_n=0`).

### ❌ Lỗi 5: Bỏ trống nhánh điều kiện gây Chốt ẩn (*Inferred Latch*) trên Quartus
- **Mơ hồ**: *"Mạch tổ hợp: khi sel=2'b00 thì y=a, khi sel=2'b01 thì y=b, khi sel=2'b10 thì y=c."* *(Thiếu trường hợp `sel=2'b11` → Quartus II sẽ sinh Latch không mong muốn và bị cổng kiểm định cảnh báo).*
- **Cách viết đúng**: Luôn chốt câu mặc định cho mạch tổ hợp: *"...các trường hợp còn lại `y = 0`"* (hoặc với mạch tuần tự: *"khi `en=0` thì giữ nguyên giá trị cũ"*).

### ❌ Lỗi 6: Đặt tên cổng trùng từ khóa Verilog hoặc gộp cả SoC lớn trong 1 lệnh
- **Tránh đặt tên chân là từ khóa ngôn ngữ**: Không đặt tên cổng là `input`, `output`, `reg`, `wire`, `module`, `begin`, `end`, `edge`, `or`, `and`, `signed`... Hãy dùng `din`, `dout`, `in_data`, `result`, `sel`, `op`.
- **Phân rã hệ thống lớn**: Hệ thống hỗ trợ tốt nhất **một module RTL tổng hợp được (tổ hợp hoặc một miền xung nhịp)**. Với thiết kế lớn (VD: UART hoàn chỉnh + FIFO + Giải mã LED 7 đoạn), hãy tạo và kiểm thử từng module con độc lập trước khi ghép trên sơ đồ `.bdf` của Quartus.

---

## 3. Cách Trả Lời Khi Chương Trình Hỏi `Bổ sung yêu cầu:`

Khi prompt ban đầu thiếu thông tin quyết định đến kết quả, chương trình sẽ hỏi lại. Thay vì chỉ gõ 1 từ cụt lủn (như `"parallel"`), hãy **trả lời kèm độ rộng bit và bản chất mạch trong 1 câu ngắn**:

- **Chưa tốt**: `parallel` *(vẫn để ngỏ độ rộng bus vào là 4, 8 hay 16 bit, tổ hợp hay có chốt clock)*.
- **Rất tốt**: `Song song tổ hợp, ngõ vào din 8 bit, ngõ ra count 4 bit, không dùng clock và reset.`

---

## 4. Mẫu Prompt Chuẩn Theo Từng Họ Mạch (Sao Chép Dùng Ngay)

### 4.1. Mạch tổ hợp & Số học
```text
Tạo module dem_bit1_song_song kiểu mạch tổ hợp. Ngõ vào din 8 bit không dấu, ngõ ra count 4 bit bằng tổng số bit 1 có trong din (từ 0 đến 8). Không dùng clock và reset.
```
```text
Tạo module cong_bao_hoa8 kiểu mạch tổ hợp. Hai ngõ vào a, b không dấu 8 bit, ngõ ra y 8 bit bằng a + b, nếu tổng lớn hơn 255 thì bão hòa giữ y = 255.
```
```text
Tạo khối alu_4bit tổ hợp gồm ngõ vào a 4 bit, b 4 bit, sel 2 bit; ngõ ra y 4 bit. Khi sel=0: y = a + b (lấy 4 bit thấp); sel=1: y = a - b; sel=2: y = a & b; sel=3: y = a ^ b.
```

### 4.2. Mạch đếm & Định thời tuần tự (Có tần số để Quartus phân tích TimeQuest Fmax/Slack)
```text
Tạo module dem_thap_phan, input clk 50 MHz, rst, en và output count 4 bit. Tại cạnh lên clk, nếu rst=1 thì count về 0 (reset đồng bộ ưu tiên cao nhất), nếu en=0 giữ nguyên, còn lại đếm tăng từ 0 đến 9 rồi quay về 0.
```
```text
Tạo module dem_bit1_noi_tiep với xung nhịp cạnh lên clk 50 MHz. Reset đồng bộ rst mức cao ưu tiên xóa count 8 bit về 0. Mỗi cạnh lên clk khi rst=0, nếu din=1 thì tăng count thêm 1, nếu din=0 giữ nguyên; sau 255 quay về 0.
```
```text
Tạo bộ tạo xung pwm_8bit tại cạnh lên clk 50 MHz. Reset đồng bộ rst=1 xóa bộ đếm nội 8 bit về 0; mỗi chu kỳ bộ đếm tăng 1 (tự quay vòng 255 về 0). Ngõ ra pwm_out = 1 khi bộ đếm nhỏ hơn duty 8 bit, ngược lại bằng 0.
```

### 4.3. Máy trạng thái hữu hạn (FSM) & Bộ nhớ
```text
Thiết kế FSM kiểu Moore tên phat_hien_1011 tại cạnh lên clk 50 MHz, reset đồng bộ rst mức cao. Ngõ vào nối tiếp din 1 bit; ngõ ra detected = 1 khi 4 bit liên tiếp gần nhất là 1011 (cho phép chồng lấp), ngược lại bằng 0.
```
```text
Thiết kế thanh ghi dịch đa năng shift_univ8 rộng 8 bit tại cạnh lên clk 50 MHz, reset đồng bộ rst=1 xóa q về 0. Ngõ chọn mode 2 bit: 00 giữ nguyên q, 01 dịch phải (đưa sin_r vào MSB), 10 dịch trái (đưa sin_l vào LSB), 11 nạp song song pdata 8 bit.
```
