// AUD-12 bad fixture: watchdog tied high regardless of counter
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
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) acc <= 9'd0;
        else if (ena) acc <= {1'b0, acc[7:0]} + {1'b0, ui_in};
    end
    assign pwm_out     = rst_n & ena & acc[8];
    assign watchdog_ok = 1'b1;
    assign uo_out      = {7'b0, pwm_out};
endmodule
