`timescale 1ns/1ps
module tb_dem_thap_phan;
    reg clk = 0;
    reg rst = 0;
    reg en = 0;
    wire [3:0] count;
    reg [3:0] expected = 0;
    reg initialized = 0;
    integer i;
    dem_thap_phan dut(.clk(clk), .rst(rst), .en(en), .count(count));

    task step;
        input reset, enable;
        begin
            rst = reset;
            en = enable;
            #4;
            if (initialized && count !== expected) begin
                $display("SPEC2RTL_FAIL output changed before rising edge, expected=%0d actual=%0d", expected, count);
                $finish;
            end
            clk = 1;
            if (rst) expected = 0;
            else if (en) expected = (expected == 9) ? 0 : expected + 1'b1;
            #4;
            if (count !== expected) begin
                $display("SPEC2RTL_FAIL step=%0d rst=%b en=%b expected=%0d actual=%0d", i, rst, en, expected, count);
                $finish;
            end
            initialized = 1;
            clk = 0;
            #2;
        end
    endtask

    initial begin
        step(1, 1);
        for (i = 0; i < 32; i = i + 1)
            step(0, (i % 4 != 2));
        step(1, 1);
        step(0, 0);
        step(0, 1);
        $display("SPEC2RTL_PASS");
        $finish;
    end
endmodule
