v {xschem version=3.4.5 file_version=1.2}
G {}
K {}
V {}
S {}
E {}
B 2 60 60 260 220 {flags=graph}
T {tt_um_prism_pwmdac top: W_digital (8-bit SDM PWM) -> pwm_net -> W_analog (rhigh+cap_cmomf LPF + buf)} 40 20 0 0 0.4 0.4 {}
N 220 120 340 120 {lab=pwm_net}
N 500 120 600 120 {lab=vout}
N 80 100 140 100 {lab=ui_in[7:0]}
N 80 140 140 140 {lab=clk}
N 80 160 140 160 {lab=rst_n}
N 80 180 140 180 {lab=ena}
N 380 80 380 100 {lab=vdd}
N 380 180 380 200 {lab=vss}
N 180 220 260 220 {lab=uo_out[7:0]}
T {W_digital: tt_um_prism_pwmdac_dig} 145 130 0 0 0.35 0.35 {}
T {W_analog: lpf_buf (10x rhigh w=0.5u l=180u + 34x cap_cmomf w=10u l=10u)} 345 130 0 0 0.35 0.35 {}
T {pwm_net} 255 110 0 0 0.3 0.3 {}
T {vout} 560 110 0 0 0.3 0.3 {}
T {vdd} 390 85 0 0 0.3 0.3 {}
T {vss} 390 190 0 0 0.3 0.3 {}
T {ui_in} 40 100 0 0 0.3 0.3 {}
T {uo_out} 265 220 0 0 0.3 0.3 {}
T {watchdog_ok} 230 165 0 0 0.3 0.3 {}
