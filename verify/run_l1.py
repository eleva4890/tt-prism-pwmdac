"""Hardened L1 Walking Skeleton oracle: real workspace RTL + IHP PDK lpf_buf.cir + GDS/sch checks."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from common import (
    inspect_workspace_gds,
    inspect_workspace_sch,
    resolve_contained_rtl,
    run_digital_corner,
    simulate_lpf_pvt_point,
    validate_and_measure_lpf_netlist,
)
from run_work import _handle_qualification


def main():
    _handle_qualification()
    ana_dir = Path('workspace/cells/W_analog')
    dig_dir = Path('workspace/cells/W_digital')
    top_dir = Path('workspace/top')

    cir_ok, cir_errs, cir_info = validate_and_measure_lpf_netlist(ana_dir / 'lpf_buf.cir')
    dig = json.loads((dig_dir / 'design.json').read_text(encoding='utf-8'))
    rtl = resolve_contained_rtl(dig_dir, str(dig.get('rtl', '')))
    gds_ok, gds_errs, _gds_info = inspect_workspace_gds(top_dir / 'tt_um_prism_pwmdac.gds')
    sch_ok, sch_errs, _sch_info = inspect_workspace_sch(top_dir / 'tt_um_prism_pwmdac.sch')

    raw_hasher = sha256()
    blockers = list(cir_errs) + list(gds_errs) + list(sch_errs)
    duty_err = 255
    ones_128 = -1
    ripple_mv = 9999

    with TemporaryDirectory(prefix='tt-l1-') as td_s:
        td = Path(td_s)
        ok_d, measured, d_err, d_errs, raw_d = run_digital_corner(rtl, [128], 'tt', td)
        raw_hasher.update(raw_d)
        blockers.extend(d_errs)
        duty_err = d_err
        ones_128 = measured.get('128', -1)
        if cir_ok:
            ripple_mv, _idd, raw_a = simulate_lpf_pvt_point(
                cir_info['text'], corner='ff', vdd_mv=1320, temp_c=85,
                wire_cap_ff=0, td=td, tag='l1_ff',
            )
            raw_hasher.update(raw_a)
            if ripple_mv > 20:
                blockers.append(f'analog_ripple={ripple_mv} mVpp > 20 at ff/1.32V/85C')
        if duty_err > 1 or not ok_d:
            blockers.append(f'digital_duty_err={duty_err} > 1')

    raw_sha = raw_hasher.hexdigest()
    metrics = {
        'duty_ones_at_128': ones_128,
        'duty_err_lsb': duty_err,
        'ripple_mvpp': ripple_mv,
        'functional': 1 if (duty_err <= 1 and cir_ok) else 0,
        'environment': 1 if (gds_ok and sch_ok) else 0,
        'feasibility': 1 if ripple_mv <= 20 else 0,
    }
    print(json.dumps({
        'schema': 'prism.l1-measurement/v1',
        'recipe': 'tt-l1/v2',
        'corners': ['tt', 'ff'],
        'metrics': metrics,
        'blockers': blockers,
        'raw_sha256': raw_sha,
        'visuals': [],
    }, sort_keys=True))


if __name__ == '__main__':
    main()
