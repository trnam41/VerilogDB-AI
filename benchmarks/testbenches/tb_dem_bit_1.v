module tb_dem_bit_1;
  reg clk = 0, rst = 0, din = 0;
  wire [7:0] count;
  reg [7:0] expected = 0;
  integer i;
  dem_bit_1 dut(.clk(clk), .rst(rst), .din(din), .count(count));
  task step;
    input reset, bit_in;
    begin
      rst = reset; din = bit_in; #2;
      if (i > 0 && count !== expected) begin
        $display("SPEC2RTL_FAIL output changed before clock"); $finish;
      end
      clk = 1;
      expected = rst ? 0 : expected + din;
      #2;
      if (count !== expected) begin
        $display("SPEC2RTL_FAIL step=%0d expected=%0d actual=%0d", i, expected, count); $finish;
      end
      clk = 0; #2;
    end
  endtask
  initial begin
    i = 0;
    step(1, 1);
    for (i = 1; i <= 400; i = i + 1) step(0, i % 3 != 0);
    step(1, 1); step(0, 0); step(0, 1);
    $display("SPEC2RTL_PASS"); $finish;
  end
endmodule
