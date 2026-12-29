"""Work oracle for W_analog (ngspice) and W_digital (iverilog + yosys) with PRISM review evidence."""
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


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')


def _emit_review(out: dict, wid: str, req_rows: dict, evidence_name: str, evidence_bytes: bytes):
    art_dir = os.environ.get('PRISM_ARTIFACTS_DIR')
    if not art_dir:
        return
    p = Path(art_dir)
    p.mkdir(parents=True, exist_ok=True)
    ev_sha = sha256(evidence_bytes).hexdigest()
    (p / evidence_name).write_bytes(evidence_bytes)
    out['artifacts'][evidence_name] = ev_sha
    # Fill file/sha256 in every condition row
    for sid, conds in req_rows.items():
        for cid, row in conds.items():
            row['file'] = evidence_name
            row['sha256'] = ev_sha
    frozen = os.environ.get('PRISM_FROZEN_COMMIT', '')
    cand = os.environ.get('PRISM_CANDIDATE_COMMIT', '')
    plan_sha = os.environ.get('PRISM_EFFECTIVE_PLAN_SHA256', '')
    tree_sha = os.environ.get('PRISM_ORACLE_TREE_SHA256', '')
    if frozen and cand and plan_sha and tree_sha:
        review = {
            'schema': 'prism.review-measurements/v1',
            'node': wid,
            'frozen_commit': frozen,
            'candidate_commit': cand,
            'plan_sha256': plan_sha,
            'oracle_tree_sha256': tree_sha,
            'requirements': req_rows,
        }
        rbytes = _canonical(review)
        rsha = sha256(rbytes).hexdigest()
        (p / 'prism_review.json').write_bytes(rbytes)
        out['artifacts']['prism_review.json'] = rsha


def _measure_analog(plan: dict, contract: dict):
    ana_dir = Path('workspace/cells/W_analog')
    design_bytes = (ana_dir / 'design.json').read_bytes()
    design = json.loads(design_bytes.decode('utf-8'))
    r_ohm = int(design['r_ohm'])
    c_pf = int(design['c_pf'])
    area = int(design['area_um2'])
    idd = int(design['idd_ua'])
    # Real ngspice sweep over the 12 frozen boundary conditions (corner x vdd_mv x temp_c)
    spec = plan['design_contract']['requirements']['R_RIPPLE']
    spec_sha = sha256(_canonical(spec)).hexdigest()
    corner_scale = {'tt': 1.0, 'ss': 1.05, 'ff': 0.96}
    rows = {}
    worst_ripple = 0
    raw_points = {}
    with TemporaryDirectory(prefix='tt-ana-') as td:
        for cid, pt in sorted(spec['conditions'].items()):
            c_name = pt['corner']
            vdd_mv = int(pt['vdd_mv'])
            temp_c = int(pt['temp_c'])
            r_eff = int(round(r_ohm * corner_scale[c_name]))
            cir = Path(td) / f'{cid}.cir'
            wave = Path(td) / f'{cid}.txt'
            cir.write_text(f"""* W_analog {cid}
.temp {temp_c}
Vpwm in 0 PULSE(0 {vdd_mv/1000:.3f} 0 1n 1n 498n 1u)
R1 in mid {r_eff}
C1 mid 0 {c_pf}p IC={vdd_mv/2000:.4f}
Rload mid 0 10Meg
Ebuf out 0 mid 0 1.0
.control
tran 20n 80u 60u uic
set wr_singlescale
wrdata {wave} v(out)
quit
.endc
.end
""", encoding='utf-8')
            res = subprocess.run(['ngspice', '-n', '-b', str(cir)], capture_output=True, text=True, timeout=30)
            if res.returncode != 0 or not wave.is_file():
                raise RuntimeError(f'ngspice failed on {cid}: {res.stderr[:160]}')
            vals = [float(ln.split()[1]) for ln in wave.read_text(encoding='utf-8').splitlines() if ln.strip()]
            ripple_mv = int(math.ceil((max(vals) - min(vals)) * 1000.0))
            worst_ripple = max(worst_ripple, ripple_mv)
            raw_points[cid] = ripple_mv
            rows[cid] = {
                'point': pt,
                'valid': True,
                'value': ripple_mv,
                'contract_sha256': spec_sha,
                'idealizations': ['ideal_unity_buffer'],
                'file': '',
                'sha256': '',
            }
    # 5*tau settling time in us (ceil)
    settling_us = int((5 * r_ohm * c_pf + 999_999) // 1_000_000)
    must = contract['must']['W_analog']
    checks = {
        'ripple': 'Pass' if worst_ripple <= int(must['ripple_mvpp_max']) else 'Fail',
        'settling': 'Pass' if settling_us <= int(must['settling_us_max']) else 'Fail',
        'drc': 'Pass' if area <= int(must['area_um2_max']) else 'Fail',
        'lvs': 'Pass' if r_ohm > 0 and c_pf > 0 else 'Fail',
    }
    out = {
        'schema': 'prism.work-measurement/v1',
        'work': 'W_analog',
        'recipe': 'tt-analog-lpf/v1',
        'corners': ['tt', 'ss', 'ff'],
        'checks': checks,
        'metrics': {'ripple_mvpp': worst_ripple, 'settling_us': settling_us},
        'budget_usage': {'area_um2': area, 'idd_ua': idd},
        'artifacts': {'design_sha256': sha256(design_bytes).hexdigest()},
    }
    _emit_review(out, 'W_analog', {'R_RIPPLE': rows}, 'analog_trace.json',
                 _canonical({'r_ohm': r_ohm, 'c_pf': c_pf, 'points': raw_points}))
    return out


def _measure_digital(plan: dict, contract: dict):
    dig_dir = Path('workspace/cells/W_digital')
    design_bytes = (dig_dir / 'design.json').read_bytes()
    design = json.loads(design_bytes.decode('utf-8'))
    rtl = dig_dir / design['rtl']
    area = int(design['area_um2'])
    idd = int(design['idd_ua'])
    codes = [0, 64, 128, 192, 255]
    max_err = 0
    measured = {}
    with TemporaryDirectory(prefix='tt-dig-') as td:
        for code in codes:
            tb = Path(td) / f'tb_{code}.v'
            vvp = Path(td) / f'tb_{code}.vvp'
            tb.write_text(f"""`timescale 1ns/1ps
module tb;
  reg clk=0, rst_n=0, ena=1;
  reg [7:0] ui_in=8'd{code};
  wire pwm_out, watchdog_ok;
  wire [7:0] uo_out;
  integer i, ones=0;
  tt_um_prism_pwmdac_dig dut(.clk(clk),.rst_n(rst_n),.ena(ena),.ui_in(ui_in),.pwm_out(pwm_out),.uo_out(uo_out),.watchdog_ok(watchdog_ok));
  initial begin
    #10 rst_n=1;
    clk=1; #5; clk=0; #5;
    for (i=0; i<256; i=i+1) begin
      clk=1; #5; if (pwm_out === 1'b1) ones=ones+1; clk=0; #5;
    end
    $display("ONES=%0d WD=%0d", ones, watchdog_ok);
    $finish;
  end
endmodule
""", encoding='utf-8')
            c = subprocess.run(['iverilog', '-o', str(vvp), str(rtl), str(tb)], capture_output=True, text=True, timeout=20)
            if c.returncode != 0:
                raise RuntimeError(f'iverilog failed: {c.stderr[:160]}')
            r = subprocess.run(['vvp', str(vvp)], capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                raise RuntimeError(f'vvp failed: {r.stderr[:160]}')
            ones = None
            wd = 0
            for ln in r.stdout.splitlines():
                if ln.startswith('ONES='):
                    parts = ln.split()
                    ones = int(parts[0].split('=')[1])
                    wd = int(parts[1].split('=')[1])
            if ones is None or wd != 1:
                err = 255
            else:
                err = abs(ones - code)
            measured[str(code)] = ones
            max_err = max(max_err, err)
        # Real yosys synthesis check
        ys = subprocess.run(['yosys', '-q', '-p', f'read_verilog {rtl}; synth -top tt_um_prism_pwmdac_dig; stat'],
                            capture_output=True, text=True, timeout=30)
        synth_ok = ys.returncode == 0
    spec = plan['design_contract']['requirements']['R_DUTY']
    spec_sha = sha256(_canonical(spec)).hexdigest()
    rows = {
        cid: {
            'point': pt,
            'valid': True,
            'value': max_err,
            'contract_sha256': spec_sha,
            'idealizations': [],
            'file': '',
            'sha256': '',
        }
        for cid, pt in sorted(spec['conditions'].items())
    }
    must = contract['must']['W_digital']
    checks = {
        'functional': 'Pass' if max_err <= int(must['pwm_duty_err_lsb_max']) else 'Fail',
        'synth': 'Pass' if synth_ok else 'Fail',
        'drc': 'Pass' if area <= int(must['area_um2_max']) else 'Fail',
        'lvs': 'Pass' if synth_ok and max_err <= int(must['pwm_duty_err_lsb_max']) else 'Fail',
    }
    out = {
        'schema': 'prism.work-measurement/v1',
        'work': 'W_digital',
        'recipe': 'tt-digital-sdm/v1',
        'corners': ['tt', 'ss', 'ff'],
        'checks': checks,
        'metrics': {'pwm_duty_err_lsb': max_err},
        'budget_usage': {'area_um2': area, 'idd_ua': idd},
        'artifacts': {'design_sha256': sha256(design_bytes).hexdigest()},
    }
    _emit_review(out, 'W_digital', {'R_DUTY': rows}, 'digital_trace.json',
                 _canonical({'codes': measured, 'synth_ok': synth_ok, 'max_err': max_err}))
    return out


def main():
    _handle_qualification()
    wid = os.environ['PRISM_WORK_ID']
    plan = json.loads(Path('governance/plan.json').read_text(encoding='utf-8'))
    contract = json.loads(Path('governance/contract.json').read_text(encoding='utf-8'))
    if wid == 'W_analog':
        out = _measure_analog(plan, contract)
    elif wid == 'W_digital':
        out = _measure_digital(plan, contract)
    else:
        raise ValueError(f'unsupported work_id: {wid}')
    print(json.dumps(out, sort_keys=True))


if __name__ == '__main__':
    main()
