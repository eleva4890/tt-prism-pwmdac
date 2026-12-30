"""Hardened Integration oracle I_top: real GDS/sch inspection + 17-code iverilog->ngspice PDK sweep."""
from __future__ import annotations

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from common import (
    INL_CODES_17,
    canonical,
    inspect_workspace_gds,
    inspect_workspace_sch,
    resolve_contained_rtl,
    run_digital_corner,
    simulate_lpf_mean_vout,
    simulate_lpf_pvt_point,
    validate_and_measure_lpf_netlist,
)


from run_work import _handle_qualification


def main():
    _handle_qualification()
    plan = json.loads(Path('governance/plan.json').read_text(encoding='utf-8'))
    contract = json.loads(Path('governance/contract.json').read_text(encoding='utf-8'))
    must = contract['must']['I_top']
    ana_dir = Path('workspace/cells/W_analog')
    dig_dir = Path('workspace/cells/W_digital')
    top_dir = Path('workspace/top')

    gds_path = top_dir / 'tt_um_prism_pwmdac.gds'
    sch_path = top_dir / 'tt_um_prism_pwmdac.sch'
    cir_path = ana_dir / 'lpf_buf.cir'

    gds_ok, gds_errs, gds_info = inspect_workspace_gds(gds_path, max_w_um=160.0, max_h_um=100.0)
    sch_ok, sch_errs, sch_info = inspect_workspace_sch(sch_path)
    cir_ok, cir_errs, cir_info = validate_and_measure_lpf_netlist(cir_path)

    dig_design = json.loads((dig_dir / 'design.json').read_text(encoding='utf-8'))
    try:
        rtl_name = str(dig_design.get('rtl', ''))
        if rtl_name != 'tt_um_prism_pwmdac_dig.v':
            raise ValueError(f'RTL filename must be pinned to tt_um_prism_pwmdac_dig.v, got {rtl_name!r}')
        rtl = resolve_contained_rtl(dig_dir, rtl_name)
        rtl_ok = True
        rtl_errs = []
    except Exception as exc:
        rtl = None
        rtl_ok = False
        rtl_errs = [str(exc)]

    wire_cap_ff = int(gds_info.get('wire_cap_ff', 9999)) if gds_ok else 9999
    total_area = int(gds_info.get('area_um2', 999999)) if gds_ok else 999999

    obl = plan['design_contract']['obligations'][0]
    obl_sha = sha256(canonical(obl)).hexdigest()
    spec = plan['design_contract']['requirements']['R_INL']
    spec_sha = sha256(canonical(spec)).hexdigest()

    all_errors = list(gds_errs) + list(sch_errs) + list(cir_errs) + list(rtl_errs)
    raw_hasher = sha256()
    per_corner_inl = {}
    per_corner_pex_rip = {}
    worst_inl = 0
    worst_pex_rip = 0
    duties_by_corner = {}

    if cir_ok and rtl_ok and gds_ok and sch_ok:
        with TemporaryDirectory(prefix='tt-top-') as td_s:
            td = Path(td_s)
            for cid, pt in sorted(spec['conditions'].items()):
                crn = pt['corner']
                vdd_mv = int(pt.get('vdd_mv', 1200))
                temp_c = int(pt.get('temp_c', 85 if crn == 'ff' else 27))
                ok_d, measured, _err, derrs, raw_d = run_digital_corner(rtl, INL_CODES_17, crn, td)
                raw_hasher.update(f'dig_{cid}:'.encode() + raw_d)
                duties_by_corner[cid] = measured
                all_errors.extend(derrs)
                if not ok_d:
                    per_corner_inl[cid] = 255
                    worst_inl = 255
                else:
                    c_inl = 0
                    vdd_v = vdd_mv / 1000.0
                    lsb_v = vdd_v / 256.0
                    for code in INL_CODES_17:
                        ones = measured[str(code)]
                        vavg, raw_v = simulate_lpf_mean_vout(
                            cir_info['text'],
                            corner=crn,
                            vdd_mv=vdd_mv,
                            temp_c=temp_c,
                            duty_frac=ones / 256.0,
                            wire_cap_ff=wire_cap_ff,
                            td=td,
                            tag=f'inl_{cid}_{code}',
                        )
                        raw_hasher.update(raw_v)
                        code_est = vavg / lsb_v
                        err_lsb = int(math.ceil(abs(code_est - code) - 1e-9))
                        c_inl = max(c_inl, err_lsb)
                    per_corner_inl[cid] = c_inl
                    worst_inl = max(worst_inl, c_inl)

                rip_mv, _idd_ua, raw_r = simulate_lpf_pvt_point(
                    cir_info['text'],
                    corner=crn,
                    vdd_mv=1320 if crn == 'ff' else vdd_mv,
                    temp_c=85 if crn == 'ff' else temp_c,
                    wire_cap_ff=wire_cap_ff,
                    td=td,
                    tag=f'pex_{cid}',
                )
                raw_hasher.update(f'pex_{cid}:'.encode() + raw_r)
                per_corner_pex_rip[cid] = rip_mv
                worst_pex_rip = max(worst_pex_rip, rip_mv)
    else:
        worst_inl = 255
        worst_pex_rip = 9999

    raw_sha = raw_hasher.hexdigest()
    drc_ok = gds_ok and total_area <= int(must['area_um2_max'])
    lin_ok = cir_ok and rtl_ok and not all_errors and worst_inl <= int(must['inl_lsb_max'])
    pex_ok = gds_ok and cir_ok and wire_cap_ff <= 200 and worst_pex_rip <= 20
    lvs_ok = gds_ok and sch_ok and cir_ok and rtl_ok and lin_ok and pex_ok

    checks = {
        'linearity': 'Pass' if lin_ok else 'Fail',
        'drc': 'Pass' if drc_ok else 'Fail',
        'lvs': 'Pass' if lvs_ok else 'Fail',
        'pex_post_sim': 'Pass' if pex_ok else 'Fail',
        f'closure:{obl_sha}': 'Pass' if pex_ok else 'Fail',
    }

    artifacts = {'raw_sha256': raw_sha}
    art_dir = os.environ.get('PRISM_ARTIFACTS_DIR')
    if art_dir:
        p = Path(art_dir)
        p.mkdir(parents=True, exist_ok=True)
        ev_bytes = canonical({
            'codes': INL_CODES_17,
            'duties_by_corner': duties_by_corner,
            'per_corner_inl_lsb': per_corner_inl,
            'per_corner_pex_ripple_mvpp': per_corner_pex_rip,
            'wire_cap_ff': wire_cap_ff,
            'gds': gds_info,
            'sch': sch_info,
            'errors': all_errors,
            'raw_sha256': raw_sha,
        })
        ev_sha = sha256(ev_bytes).hexdigest()
        (p / 'top_trace.json').write_bytes(ev_bytes)
        artifacts['top_trace.json'] = ev_sha

        # Copy verified workspace GDS/schematic verbatim (never fabricate!)
        if sch_ok and sch_path.is_file():
            dst_sch = p / 'tt_um_prism_pwmdac.sch'
            shutil.copyfile(sch_path, dst_sch)
            artifacts['tt_um_prism_pwmdac.sch'] = sha256(dst_sch.read_bytes()).hexdigest()
        if gds_ok and gds_path.is_file():
            dst_gds = p / 'tt_um_prism_pwmdac.gds'
            shutil.copyfile(gds_path, dst_gds)
            artifacts['tt_um_prism_pwmdac.gds'] = sha256(dst_gds.read_bytes()).hexdigest()

        frozen = os.environ.get('PRISM_FROZEN_COMMIT', '')
        cand = os.environ.get('PRISM_CANDIDATE_COMMIT', '')
        plan_sha = os.environ.get('PRISM_EFFECTIVE_PLAN_SHA256', '')
        tree_sha = os.environ.get('PRISM_ORACLE_TREE_SHA256', '')
        if frozen and cand and plan_sha and tree_sha and per_corner_inl:
            rows = {
                cid: {
                    'point': pt,
                    'valid': True,
                    'value': int(per_corner_inl[cid]),
                    'contract_sha256': spec_sha,
                    'idealizations': ['ideal_unity_buffer', 'cap_cmomf_nominal_corner_only', 'rbias_quiescent_load'],
                    'file': 'top_trace.json',
                    'sha256': ev_sha,
                }
                for cid, pt in sorted(spec['conditions'].items())
            }
            closures = [
                {
                    'obligation_id': 'contract:' + obl['id'],
                    'obligation_sha256': obl_sha,
                    'check': obl['check'],
                    'plan_sha256': plan_sha,
                    'oracle_tree_sha256': tree_sha,
                    'evidence': obl['evidence'],
                    'sha256': ev_sha,
                    'result': 'Pass' if pex_ok else 'Fail',
                }
            ]
            review = {
                'schema': 'prism.review-measurements/v1',
                'node': 'I_top',
                'frozen_commit': frozen,
                'candidate_commit': cand,
                'plan_sha256': plan_sha,
                'oracle_tree_sha256': tree_sha,
                'requirements': {'R_INL': rows},
                'closures': closures,
            }
            rbytes = canonical(review)
            (p / 'prism_review.json').write_bytes(rbytes)
            artifacts['prism_review.json'] = sha256(rbytes).hexdigest()

    out = {
        'schema': 'prism.integration-measurement/v1',
        'node': 'I_top',
        'recipe': 'tt-top-1x1/v2',
        'corners': ['tt', 'ss', 'ff'],
        'checks': checks,
        'metrics': {
            'inl_lsb': worst_inl,
            'pex_ripple_mvpp': worst_pex_rip,
            'wire_cap_ff': wire_cap_ff,
        },
        'artifacts': artifacts,
    }
    print(json.dumps(out, sort_keys=True))


if __name__ == '__main__':
    main()
