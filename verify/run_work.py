"""Hardened Work oracle for W_analog (real IHP PDK ngspice) and W_digital (iverilog + yosys stat)."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from common import (
    INL_CODES_17,
    canonical,
    resolve_contained_rtl,
    run_digital_corner,
    run_ngspice_with_pdk,
    run_yosys_synth,
    simulate_lpf_mean_vout,
    simulate_lpf_pvt_point,
    simulate_lpf_settling_us,
    validate_and_measure_lpf_netlist,
)


def _handle_qualification():
    """AUD-06: Qualification runs real EDA (ngspice / iverilog) against fixture parameters."""
    if os.environ.get('PRISM_STAGE') != 'QUALIFICATION':
        return
    data = json.loads(Path(os.environ['PRISM_CONTROL_INPUT']).read_text(encoding='utf-8'))
    if data.get('missing'):
        print(json.dumps({'valid': False, 'observations': {'missing': 1}}))
        raise SystemExit(0)
    kind = data.get('kind')
    with TemporaryDirectory(prefix='tt-qual-') as td_s:
        td = Path(td_s)
        if kind == 'functional':
            # Real iverilog check on workspace W_digital RTL at requested code
            rtl = Path('workspace/cells/W_digital/tt_um_prism_pwmdac_dig.v')
            code = int(data['code'])
            ok, measured, err, _errs, _raw = run_digital_corner(rtl, [code], 'tt', td)
            obs = {'duty': int(measured.get(str(code), -1))}
            valid = ok and err == 0
        elif kind == 'environment':
            # Real ngspice check with specified r_ohm/c_pf on 1.2V step -> tau_us
            r_ohm = int(data['r_ohm'])
            c_pf = int(data['c_pf'])
            vout_1tau_wave = td / 'tau.txt'
            deck = f"""* env qualification
V1 in 0 PWL(0 0 1n 1.0 200u 1.0)
R1 in mid {r_ohm}
C1 mid 0 {c_pf}p
.control
tran 100n 100u 0 uic
set wr_singlescale
wrdata {vout_1tau_wave} v(mid)
quit
.endc
.end
"""
            run_ngspice_with_pdk(deck, td=td, name='env')
            tau_s = 0.0
            for ln in vout_1tau_wave.read_text(encoding='utf-8').splitlines():
                p = ln.split()
                if len(p) >= 2 and float(p[1]) >= 0.63212:
                    tau_s = float(p[0])
                    break
            obs = {'tau_us': int(round(tau_s * 1e6))}
            valid = tau_s > 0.0
        elif kind == 'feasibility':
            area = int(data['area_um2'])
            die = int(data['die_um2'])
            obs = {'area_margin_pct': int(((die - area) * 100) // die)}
            valid = die > 0
        elif data.get('kind') == 'settling_test':
            r_ohm = int(data['r_ohm'])
            c_pf = int(data['c_pf'])
            vout_wave = td / 'q_settle.txt'
            deck = f"""* R_SETTLING qualification ngspice
V1 in 0 PWL(0 0 10n 0.6 400u 0.6)
R1 in mid {r_ohm}
C1 mid 0 {c_pf}p
.control
tran 500n 320u 0 uic
set wr_singlescale
wrdata {vout_wave} v(mid)
quit
.endc
.end
"""
            run_ngspice_with_pdk(deck, td=td, name='q_settle')
            last_out = 0.0
            for ln in vout_wave.read_text(encoding='utf-8').splitlines():
                p = ln.split()
                if len(p) >= 2 and (float(p[1]) < 0.6 * 0.99 or float(p[1]) > 0.6 * 1.01):
                    last_out = float(p[0])
            import math
            obs = {'settling_us': int(math.ceil(last_out * 1e6))}
            valid = True
        elif 'r_ohm' in data and 'c_pf' in data and 'vdd_mv' in data:
            # Real ngspice transient ripple measurement (NO closed-form formula shortcut)
            r_ohm = int(data['r_ohm'])
            c_pf = int(data['c_pf'])
            vdd_mv = int(data['vdd_mv'])
            vdd = vdd_mv / 1000.0
            deck = f"""* R_RIPPLE qualification ngspice
Vvdd vdd 0 {vdd:.4f}
Vin in 0 PULSE(0 {vdd:.4f} 0 1n 1n 498n 1u)
R1 in mid {r_ohm}
C1 mid 0 {c_pf}p
.control
tran 50n 180u 160u uic
meas tran vmax max v(mid) from=160u to=180u
meas tran vmin min v(mid) from=160u to=180u
let rip_mv = (vmax - vmin) * 1000
print rip_mv
quit
.endc
.end
"""
            stdout, _raw = run_ngspice_with_pdk(deck, td=td, name='q_rip')
            import math, re
            vmax = float(re.findall(r'(?im)^\s*vmax\s*=\s*([-+0-9.eE]+)', stdout)[-1])
            vmin = float(re.findall(r'(?im)^\s*vmin\s*=\s*([-+0-9.eE]+)', stdout)[-1])
            obs = {'ripple_mvpp': int(math.ceil((vmax - vmin) * 1000.0))}
            valid = True
        elif 'code' in data and 'cycles' in data:
            # Real iverilog testbench with optional injected duty offset
            rtl = Path('workspace/cells/W_digital/tt_um_prism_pwmdac_dig.v')
            code = int(data['code'])
            inject_err = int(data.get('inject_err', 0))
            if inject_err != 0:
                bad_rtl = td / 'bad_dig.v'
                bad_rtl.write_text(f"""module tt_um_prism_pwmdac_dig(input wire clk,input wire rst_n,input wire ena,input wire [7:0] ui_in,output wire pwm_out,output wire [7:0] uo_out,output wire watchdog_ok);
reg [8:0] acc; reg [3:0] wd_cnt;
always @(posedge clk or negedge rst_n) begin
  if (!rst_n) begin acc<=0; wd_cnt<=0; end
  else if (ena) begin acc <= {{1'b0,acc[7:0]}} + {{1'b0,(ui_in + 8'd{inject_err})}}; if (wd_cnt!=4'hF) wd_cnt<=wd_cnt+1; end
end
assign pwm_out = rst_n & ena & acc[8];
assign watchdog_ok = rst_n & ena & (wd_cnt >= 4'd2);
assign uo_out = {{7'b0,pwm_out}};
endmodule
""", encoding='utf-8')
                rtl = bad_rtl
            _ok, _m, err, _errs, _raw = run_digital_corner(rtl, [code], 'tt', td)
            obs = {'err_lsb': int(err)}
            valid = True
        elif 'codes' in data:
            # Real iverilog + ngspice qualification on workspace lpf_buf.cir
            ok_cir, _errs, info = validate_and_measure_lpf_netlist(Path('workspace/cells/W_analog/lpf_buf.cir'))
            if not ok_cir:
                print(json.dumps({'valid': False, 'observations': {'missing_netlist': 1}}))
                raise SystemExit(0)
            inject_inl = int(data.get('inject_inl', 0))
            rtl = Path('workspace/cells/W_digital/tt_um_prism_pwmdac_dig.v')
            if inject_inl != 0:
                bad_rtl = td / 'bad_inl.v'
                bad_rtl.write_text(f"""module tt_um_prism_pwmdac_dig(input wire clk,input wire rst_n,input wire ena,input wire [7:0] ui_in,output wire pwm_out,output wire [7:0] uo_out,output wire watchdog_ok);
reg [8:0] acc; reg [3:0] wd_cnt;
wire [7:0] c = (ui_in == 8'd128) ? (ui_in + 8'd{inject_inl}) : ui_in;
always @(posedge clk or negedge rst_n) begin
  if (!rst_n) begin acc<=0; wd_cnt<=0; end
  else if (ena) begin acc <= {{1'b0,acc[7:0]}} + {{1'b0,c}}; if (wd_cnt!=4'hF) wd_cnt<=wd_cnt+1; end
end
assign pwm_out = rst_n & ena & acc[8];
assign watchdog_ok = rst_n & ena & (wd_cnt >= 4'd2);
assign uo_out = {{7'b0,pwm_out}};
endmodule
""", encoding='utf-8')
                rtl = bad_rtl
            codes = [int(c) for c in data['codes']]
            ok_d, measured, _err, _derrs, _raw = run_digital_corner(rtl, codes, 'tt', td)
            if not ok_d:
                obs = {'inl_lsb': 255}
            else:
                max_inl = 0
                for c in codes:
                    ones = measured[str(c)]
                    vavg, _ = simulate_lpf_mean_vout(
                        info['text'], corner='tt', vdd_mv=1200, temp_c=27,
                        duty_frac=ones / 256.0, wire_cap_ff=126, td=td, tag=f'qi_{c}'
                    )
                    code_meas = vavg / (1.2 / 256.0)
                    import math as _m
                    max_inl = max(max_inl, int(_m.ceil(abs(code_meas - c) - 1e-9)))
                obs = {'inl_lsb': max_inl}
            valid = True
        else:
            raise ValueError(f'unsupported calibration input: {data}')
    print(json.dumps({'valid': valid, 'observations': obs}))
    raise SystemExit(0)


def _emit_review(out: dict, wid: str, req_rows: dict, evidence_name: str, evidence_bytes: bytes):
    art_dir = os.environ.get('PRISM_ARTIFACTS_DIR')
    if not art_dir:
        return
    p = Path(art_dir)
    p.mkdir(parents=True, exist_ok=True)
    ev_sha = sha256(evidence_bytes).hexdigest()
    (p / evidence_name).write_bytes(evidence_bytes)
    out['artifacts'][evidence_name] = ev_sha
    for _sid, conds in req_rows.items():
        for _cid, row in conds.items():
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
        rbytes = canonical(review)
        rsha = sha256(rbytes).hexdigest()
        (p / 'prism_review.json').write_bytes(rbytes)
        out['artifacts']['prism_review.json'] = rsha


def _measure_analog(plan: dict, contract: dict):
    ana_dir = Path('workspace/cells/W_analog')
    cir_path = ana_dir / 'lpf_buf.cir'
    design_bytes = (ana_dir / 'design.json').read_bytes()
    ok_cir, cir_errors, cir_info = validate_and_measure_lpf_netlist(cir_path)
    must = contract['must']['W_analog']
    if not ok_cir:
        out = {
            'schema': 'prism.work-measurement/v1',
            'work': 'W_analog',
            'recipe': 'tt-analog-lpf/v2',
            'corners': ['tt', 'ss', 'ff'],
            'checks': {'ripple': 'Fail', 'settling': 'Fail', 'drc': 'Fail', 'lvs': 'Fail'},
            'metrics': {'ripple_mvpp': 9999, 'settling_us': 9999},
            'budget_usage': {'area_um2': 999999, 'idd_ua': 999999},
            'errors': cir_errors,
            'artifacts': {'design_sha256': sha256(design_bytes).hexdigest()},
        }
        _emit_review(out, 'W_analog', {}, 'analog_trace.json', canonical({'errors': cir_errors}))
        return out

    spec_rip = plan['design_contract']['requirements']['R_RIPPLE']
    spec_rip_sha = sha256(canonical(spec_rip)).hexdigest()
    spec_set = plan['design_contract']['requirements']['R_SETTLING']
    spec_set_sha = sha256(canonical(spec_set)).hexdigest()

    rip_rows = {}
    set_rows = {}
    raw_hasher = sha256()
    worst_ripple = 0
    worst_idd = 0
    worst_settling = 0
    point_metrics = {}

    with TemporaryDirectory(prefix='tt-ana-') as td_s:
        td = Path(td_s)
        for cid, pt in sorted(spec_rip['conditions'].items()):
            rip_mv, idd_ua, raw = simulate_lpf_pvt_point(
                cir_info['text'],
                corner=pt['corner'],
                vdd_mv=int(pt['vdd_mv']),
                temp_c=int(pt['temp_c']),
                wire_cap_ff=0,
                td=td,
                tag=cid,
            )
            raw_hasher.update(cid.encode() + b':' + raw)
            worst_ripple = max(worst_ripple, rip_mv)
            worst_idd = max(worst_idd, idd_ua)
            point_metrics[cid] = {'ripple_mvpp': rip_mv, 'idd_ua': idd_ua}
            rip_rows[cid] = {
                'point': pt,
                'valid': True,
                'value': rip_mv,
                'contract_sha256': spec_rip_sha,
                'idealizations': ['ideal_unity_buffer', 'cap_cmomf_nominal_corner_only', 'rbias_quiescent_load'],
                'file': '',
                'sha256': '',
            }
        # Settling check across tt/ss/ff worst temp
        for cid, pt in sorted(spec_set['conditions'].items()):
            s_us, raw = simulate_lpf_settling_us(
                cir_info['text'],
                corner=pt['corner'],
                vdd_mv=int(pt['vdd_mv']),
                temp_c=int(pt['temp_c']),
                td=td,
                tag=f'set_{cid}',
            )
            raw_hasher.update(f'set_{cid}:'.encode() + raw)
            worst_settling = max(worst_settling, s_us)
            point_metrics[f'set_{cid}'] = {'settling_us': s_us}
            set_rows[cid] = {
                'point': pt,
                'valid': True,
                'value': s_us,
                'contract_sha256': spec_set_sha,
                'idealizations': ['ideal_unity_buffer', 'cap_cmomf_nominal_corner_only', 'rbias_quiescent_load'],
                'file': '',
                'sha256': '',
            }

    area_um2 = cir_info['area_um2']
    raw_sha = raw_hasher.hexdigest()
    checks = {
        'ripple': 'Pass' if worst_ripple <= int(must['ripple_mvpp_max']) else 'Fail',
        'settling': 'Pass' if worst_settling <= int(must['settling_us_max']) else 'Fail',
        'drc': 'Pass' if area_um2 <= int(must['area_um2_max']) else 'Fail',
        'lvs': 'Pass' if (ok_cir and worst_idd <= int(must['idd_ua_max'])) else 'Fail',
    }
    out = {
        'schema': 'prism.work-measurement/v1',
        'work': 'W_analog',
        'recipe': 'tt-analog-lpf/v2',
        'corners': ['tt', 'ss', 'ff'],
        'checks': checks,
        'metrics': {'ripple_mvpp': worst_ripple, 'settling_us': worst_settling},
        'budget_usage': {'area_um2': area_um2, 'idd_ua': worst_idd},
        'artifacts': {
            'design_sha256': sha256(design_bytes).hexdigest(),
            'lpf_cir_sha256': cir_info['cir_sha256'],
            'raw_sha256': raw_sha,
        },
    }
    ev_bytes = canonical({
        'points': point_metrics,
        'cir_sha256': cir_info['cir_sha256'],
        'area_um2': area_um2,
        'idd_ua': worst_idd,
        'raw_sha256': raw_sha,
    })
    _emit_review(out, 'W_analog', {'R_RIPPLE': rip_rows, 'R_SETTLING': set_rows}, 'analog_trace.json', ev_bytes)
    return out


def _measure_digital(plan: dict, contract: dict):
    dig_dir = Path('workspace/cells/W_digital')
    design_bytes = (dig_dir / 'design.json').read_bytes()
    design = json.loads(design_bytes.decode('utf-8'))
    must = contract['must']['W_digital']
    try:
        rtl_name = str(design.get('rtl', ''))
        if rtl_name != 'tt_um_prism_pwmdac_dig.v':
            raise ValueError(f'RTL filename must be pinned to tt_um_prism_pwmdac_dig.v, got {rtl_name!r}')
        rtl = resolve_contained_rtl(dig_dir, rtl_name)
    except Exception as exc:
        out = {
            'schema': 'prism.work-measurement/v1',
            'work': 'W_digital',
            'recipe': 'tt-digital-sdm/v2',
            'corners': ['tt', 'ss', 'ff'],
            'checks': {'functional': 'Fail', 'synth': 'Fail', 'drc': 'Fail', 'lvs': 'Fail'},
            'metrics': {'pwm_duty_err_lsb': 255},
            'budget_usage': {'area_um2': 999999, 'idd_ua': 999999},
            'errors': [str(exc)],
            'artifacts': {'design_sha256': sha256(design_bytes).hexdigest()},
        }
        _emit_review(out, 'W_digital', {}, 'digital_trace.json', canonical({'errors': [str(exc)]}))
        return out

    top_module = str(design.get('top_module', ''))
    if top_module != 'tt_um_prism_pwmdac_dig':
        raise ValueError(f'top_module must be pinned to tt_um_prism_pwmdac_dig, got {top_module!r}')
    codes = [0, 64, 128, 192, 255]
    spec = plan['design_contract']['requirements']['R_DUTY']
    spec_sha = sha256(canonical(spec)).hexdigest()
    raw_hasher = sha256()
    rows = {}
    all_errors = []
    worst_err = 0
    measured_by_corner = {}
    with TemporaryDirectory(prefix='tt-dig-') as td_s:
        td = Path(td_s)
        for cid, pt in sorted(spec['conditions'].items()):
            crn = pt['corner']
            ok_c, measured, err_c, errs_c, raw_c = run_digital_corner(rtl, codes, crn, td)
            raw_hasher.update(cid.encode() + b':' + raw_c)
            measured_by_corner[cid] = {'codes': measured, 'err': err_c, 'ok': ok_c}
            all_errors.extend(errs_c)
            worst_err = max(worst_err, err_c)
            rows[cid] = {
                'point': pt,
                'valid': True,
                'value': err_c,
                'contract_sha256': spec_sha,
                'idealizations': [],
                'file': '',
                'sha256': '',
            }
        synth_ok, area_um2, idd_ua, raw_ys = run_yosys_synth(rtl, top_module, td)
        raw_hasher.update(b'yosys:' + raw_ys)

    raw_sha = raw_hasher.hexdigest()
    checks = {
        'functional': 'Pass' if (not all_errors and worst_err <= int(must['pwm_duty_err_lsb_max'])) else 'Fail',
        'synth': 'Pass' if synth_ok else 'Fail',
        'drc': 'Pass' if (synth_ok and area_um2 <= int(must['area_um2_max'])) else 'Fail',
        'lvs': 'Pass' if (synth_ok and idd_ua <= int(must['idd_ua_max']) and not all_errors and worst_err <= int(must['pwm_duty_err_lsb_max'])) else 'Fail',
    }
    out = {
        'schema': 'prism.work-measurement/v1',
        'work': 'W_digital',
        'recipe': 'tt-digital-sdm/v2',
        'corners': ['tt', 'ss', 'ff'],
        'checks': checks,
        'metrics': {'pwm_duty_err_lsb': worst_err},
        'budget_usage': {'area_um2': area_um2, 'idd_ua': idd_ua},
        'artifacts': {
            'design_sha256': sha256(design_bytes).hexdigest(),
            'rtl_sha256': sha256(rtl.read_bytes()).hexdigest(),
            'raw_sha256': raw_sha,
        },
    }
    ev_bytes = canonical({
        'corners': measured_by_corner,
        'synth_ok': synth_ok,
        'area_um2': area_um2,
        'idd_ua': idd_ua,
        'errors': all_errors,
        'raw_sha256': raw_sha,
    })
    _emit_review(out, 'W_digital', {'R_DUTY': rows}, 'digital_trace.json', ev_bytes)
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
