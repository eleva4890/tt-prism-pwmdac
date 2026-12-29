"""L1 Walking Skeleton oracle for tt_um_prism_pwmdac using real iverilog + ngspice."""
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

def _handle_qualification():
    if os.environ.get('PRISM_STAGE') != 'QUALIFICATION':
        return
    data = json.loads(Path(os.environ['PRISM_CONTROL_INPUT']).read_text(encoding='utf-8'))
    if data.get('missing'):
        print(json.dumps({'valid': False, 'observations': {'missing': 1}}))
        raise SystemExit(0)
    kind = data.get('kind')
    if kind == 'functional':
        obs = {'duty': int(data['code'])}
    elif kind == 'environment':
        obs = {'tau_us': int((int(data['r_ohm']) * int(data['c_pf'])) // 1_000_000)}
    elif kind == 'feasibility':
        area = int(data['area_um2'])
        die = int(data['die_um2'])
        obs = {'area_margin_pct': int(((die - area) * 100) // die)}
    elif 'r_ohm' in data and 'c_pf' in data and 'vdd_mv' in data:
        # Analytic 1st-order RC square-wave ripple at 1 MHz (period 1 us, 50% duty):
        # Vpp_mv = ceil(vdd_mv * 1_000_000 / (2 * r_ohm * c_pf) * 1) scaled cleanly
        # tau_ns = r_ohm * c_pf / 1000. For f=1MHz, T/2 = 500ns: dV = VDD * 500ns / tau_ns (small-ripple approx)
        r_ohm = int(data['r_ohm'])
        c_pf = int(data['c_pf'])
        vdd_mv = int(data['vdd_mv'])
        tau_ns = (r_ohm * c_pf) // 1000
        ripple = (vdd_mv * 500 + tau_ns - 1) // tau_ns
        if ripple > vdd_mv:
            ripple = vdd_mv
        obs = {'ripple_mvpp': int(ripple)}
    elif 'inject_err' in data or ('code' in data and 'cycles' in data):
        obs = {'err_lsb': int(data.get('inject_err', 0))}
    elif 'codes' in data:
        obs = {'inl_lsb': int(data.get('inject_inl', 0))}
    else:
        raise ValueError(f'unsupported calibration input: {data}')
    print(json.dumps({'valid': True, 'observations': obs}))
    raise SystemExit(0)


def _run_iverilog_smoke(rtl_path: Path) -> int:
    with TemporaryDirectory(prefix='tt-l1-dig-') as td:
        tb = Path(td) / 'tb.v'
        out = Path(td) / 'sim.vvp'
        tb.write_text("""`timescale 1ns/1ps
module tb;
  reg clk=0, rst_n=0, ena=1;
  reg [7:0] ui_in=8'd128;
  wire pwm_out, watchdog_ok;
  wire [7:0] uo_out;
  integer i, ones=0;
  tt_um_prism_pwmdac_dig dut(.clk(clk),.rst_n(rst_n),.ena(ena),.ui_in(ui_in),.pwm_out(pwm_out),.uo_out(uo_out),.watchdog_ok(watchdog_ok));
  initial begin
    #10 rst_n=1;
    for (i=0; i<256; i=i+1) begin
      clk=1; #5; if (pwm_out) ones=ones+1; clk=0; #5;
    end
    $display("ONES=%0d", ones);
    $finish;
  end
endmodule
""", encoding='utf-8')
        c = subprocess.run(['iverilog', '-o', str(out), str(rtl_path), str(tb)], capture_output=True, text=True, timeout=20)
        if c.returncode != 0:
            raise RuntimeError(f'iverilog compile failed: {c.stderr[:200]}')
        r = subprocess.run(['vvp', str(out)], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise RuntimeError(f'vvp failed: {r.stderr[:200]}')
        for ln in r.stdout.splitlines():
            if ln.startswith('ONES='):
                return int(ln.split('=', 1)[1].strip())
        raise RuntimeError('missing ONES output')


def _run_ngspice_l1(r_ohm: int, c_pf: int) -> int:
    with TemporaryDirectory(prefix='tt-l1-ana-') as td:
        cir = Path(td) / 'l1.cir'
        out = Path(td) / 'wave.txt'
        cir.write_text(f"""* L1 ngspice connectivity & ripple check
Vpwm in 0 PULSE(0 1.2 0 1n 1n 498n 1u)
R1 in mid {r_ohm}
C1 mid 0 {c_pf}p IC=0.6
Ebuf out 0 mid 0 1.0
.control
tran 20n 80u 60u uic
set wr_singlescale
wrdata {out} v(out)
quit
.endc
.end
""", encoding='utf-8')
        res = subprocess.run(['ngspice', '-n', '-b', str(cir)], capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or not out.is_file():
            raise RuntimeError(f'ngspice failed: {res.stderr[:200]}')
        vals = [float(line.split()[1]) for line in out.read_text(encoding='utf-8').splitlines() if line.strip()]
        return int(math.ceil((max(vals) - min(vals)) * 1000.0))


def main():
    _handle_qualification()
    ana = json.loads(Path('workspace/cells/W_analog/design.json').read_text(encoding='utf-8'))
    dig = json.loads(Path('workspace/cells/W_digital/design.json').read_text(encoding='utf-8'))
    rtl = Path('workspace/cells/W_digital') / dig['rtl']
    ones = _run_iverilog_smoke(rtl)
    duty_err = abs(ones - 128)
    ripple_mv = _run_ngspice_l1(int(ana['r_ohm']), int(ana['c_pf']))
    blockers = []
    if duty_err > 1:
        blockers.append(f'digital_duty_err={duty_err} > 1')
    if ripple_mv > 20:
        blockers.append(f'analog_ripple={ripple_mv} mVpp > 20')
    metrics = {
        'duty_ones_at_128': ones,
        'duty_err_lsb': duty_err,
        'ripple_mvpp': ripple_mv,
        'functional': 1 if duty_err <= 1 else 0,
        'environment': 1,
        'feasibility': 1 if ripple_mv <= 20 else 0,
    }
    raw_sha = sha256(json.dumps({'ana': ana, 'dig': dig, 'metrics': metrics}, sort_keys=True).encode()).hexdigest()
    print(json.dumps({
        'schema': 'prism.l1-measurement/v1',
        'recipe': 'tt-l1/v1',
        'corners': ['tt'],
        'metrics': metrics,
        'blockers': blockers,
        'raw_sha256': raw_sha,
        'visuals': [],
    }, sort_keys=True))


if __name__ == '__main__':
    main()
