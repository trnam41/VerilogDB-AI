# Benchmark clock target: 50 MHz, internal register-to-register paths.
create_clock -name clk -period 20.000 [get_ports {clk}]
