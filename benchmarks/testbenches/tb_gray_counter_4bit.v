`timescale 1ns/1ps
module tb_gray_counter_4bit;
    reg clk = 0;
    reg rst = 0;
    reg enable = 0;
    reg [3:0] binary_count = 0;
    wire [3:0] gray_out;
    integer i;
    gray_counter_4bit dut(.clk(clk), .rst(rst), .enable(enable), .gray_out(gray_out));
    always #5 clk = ~clk;

    task step;
        input reset_now, enable_now;
        reg [3:0] previous;
        begin
            @(negedge clk);
            previous = gray_out;
            rst = reset_now;
            enable = enable_now;
            #1;
            if (gray_out !== previous) begin
                $display("SPEC2RTL_FAIL output changed before rising edge");
                $finish;
            end
            @(posedge clk);
            if (rst) binary_count = 0;
            else if (enable) binary_count = binary_count + 1'b1;
            #1;
            if (gray_out !== (binary_count ^ (binary_count >> 1))) begin
                $display("SPEC2RTL_FAIL count=%d gray_out=%b", binary_count, gray_out);
                $finish;
            end
        end
    endtask

    initial begin
        step(1, 1);
        for (i = 0; i < 38; i = i + 1)
            step(0, (i % 5) != 1);
        step(1, 1);
        step(0, 0);
        step(0, 1);
        $display("SPEC2RTL_PASS");
        $finish;
    end
endmodule
