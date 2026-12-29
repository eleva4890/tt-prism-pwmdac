// bad fixture: stuck duty output
module tt_um_prism_pwmdac_dig (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       ena,
    input  wire [7:0] ui_in,
    output wire       pwm_out,
    output wire [7:0] uo_out,
    output wire       watchdog_ok
);
    assign pwm_out     = rst_n & ena & 1'b1;
    assign watchdog_ok = rst_n & ena;
    assign uo_out      = {7'b0, pwm_out};
endmodule
