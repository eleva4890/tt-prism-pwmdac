// tt_um_prism_pwmdac_dig: 8-bit 1st-order sigma-delta / PWM DAC core + watchdog
module tt_um_prism_pwmdac_dig (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       ena,
    input  wire [7:0] ui_in,
    output wire       pwm_out,
    output wire [7:0] uo_out,
    output wire       watchdog_ok
);
    reg [8:0] acc;
    reg [3:0] wd_cnt;
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            acc    <= 9'd0;
            wd_cnt <= 4'd0;
        end else if (ena) begin
            acc    <= {1'b0, acc[7:0]} + {1'b0, ui_in};
            if (wd_cnt != 4'hF)
                wd_cnt <= wd_cnt + 4'd1;
        end else begin
            acc    <= 9'd0;
            wd_cnt <= 4'd0;
        end
    end
    assign pwm_out     = rst_n & ena & acc[8];
    assign watchdog_ok = rst_n & ena & (wd_cnt >= 4'd2);
    assign uo_out      = {7'b0, pwm_out};
endmodule
