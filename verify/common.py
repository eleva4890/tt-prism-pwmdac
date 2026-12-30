"""Shared hardened verification helpers for tt_um_prism_pwmdac (real IHP SG13CMOS5L PDK + tools)."""
from __future__ import annotations

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

FORBIDDEN_SPICE_RE = re.compile(
    r'(?im)^\s*\.(?:include|lib|control|endc|end|save|meas|alter|option|options|shell|system|ic|temp|param|nodeset|func|model)\b'
)
REQUIRED_SUBCKT_RE = re.compile(
    r'(?im)^\s*\.subckt\s+lpf_buf\s+in\s+out\s+vdd\s+vss\s*$'
)
RHIGH_RE = re.compile(
    r'(?im)^\s*X\w+\s+\S+\s+\S+\s+\S+\s+rhigh\b([^\n]*)'
)
CAP_CMOMF_RE = re.compile(
    r'(?im)^\s*X\w+\s+\S+\s+\S+\s+cap_cmomf\b([^\n]*)'
)
PARAM_VAL_RE = re.compile(r'(\w+)\s*=\s*([0-9]+(?:\.[0-9]+)?)([munpf]?)')
UNIT_SCALE = {'': 1.0, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15}

CORNER_MAP = {
    'tt': ('res_typ', 'cap_typ'),
    'ss': ('res_wcs', 'cap_wcs'),
    'ff': ('res_bcs', 'cap_bcs'),
}

INL_CODES_17 = [0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 240, 255]


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')


def resolve_pdk_ngspice_dir() -> Path:
    candidates = []
    for env_name in ('PRISM_PDK_ROOT', 'PDK_ROOT'):
        v = os.environ.get(env_name, '').strip()
        if v:
            candidates.append(Path(v))
    candidates.append(Path('/opt/prism-pdk/ihp-sg13cmos5l/e73adb4'))
    for base in candidates:
        ng = base / 'ihp-sg13cmos5l' / 'libs.tech' / 'ngspice'
        if (ng / 'models' / 'cornerRES.lib').is_file() and (ng / 'osdi' / 'cap_cmomf.osdi').is_file():
            return ng
    raise RuntimeError(f'IHP SG13CMOS5L ngspice PDK not found in {[str(c) for c in candidates]}')


def _parse_params(rest: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, num, unit in PARAM_VAL_RE.findall(rest):
        out[k.lower()] = float(num) * UNIT_SCALE[unit]
    return out


def validate_and_measure_lpf_netlist(cir_path: Path) -> tuple[bool, list[str], dict]:
    """Validate workspace lpf_buf.cir hygiene, subckt interface, and device area."""
    errors: list[str] = []
    if not cir_path.is_file():
        return False, ['missing lpf_buf.cir'], {}
    raw = cir_path.read_bytes()
    if len(raw.strip()) == 0:
        return False, ['empty lpf_buf.cir'], {}
    text = raw.decode('utf-8', errors='replace')
    if FORBIDDEN_SPICE_RE.search(text):
        errors.append('forbidden SPICE control/include directive inside lpf_buf.cir')
    if not REQUIRED_SUBCKT_RE.search(text):
        errors.append('missing .subckt lpf_buf in out vdd vss')
    if not re.search(r'(?im)^\s*\.ends\b', text):
        errors.append('missing .ends in lpf_buf.cir')

    r_area_um2 = 0.0
    c_area_um2 = 0.0
    r_count = 0
    c_count = 0
    for m in RHIGH_RE.finditer(text):
        prms = _parse_params(m.group(1))
        w_um = prms.get('w', 0.5e-6) * 1e6
        l_um = prms.get('l', 1.0e-6) * 1e6
        mult = prms.get('m', 1.0)
        r_area_um2 += w_um * l_um * mult * 1.2
        r_count += 1
    for m in CAP_CMOMF_RE.finditer(text):
        prms = _parse_params(m.group(1))
        w_um = prms.get('w', 5.0e-6) * 1e6
        l_um = prms.get('l', 5.0e-6) * 1e6
        mult = prms.get('m', 1.0)
        c_area_um2 += w_um * l_um * mult
        c_count += 1

    if r_count == 0 or c_count == 0:
        errors.append(f'lpf_buf.cir must contain IHP rhigh and cap_cmomf devices (r={r_count}, c={c_count})')

    area_um2 = int(math.ceil(r_area_um2 + c_area_um2))
    info = {
        'cir_sha256': sha256(raw).hexdigest(),
        'r_segments': r_count,
        'c_devices': c_count,
        'r_area_um2': int(math.ceil(r_area_um2)),
        'c_area_um2': int(math.ceil(c_area_um2)),
        'area_um2': area_um2,
        'text': text,
    }
    return len(errors) == 0, errors, info


def run_ngspice_with_pdk(body_text: str, *, td: Path, name: str, timeout: int = 30) -> tuple[str, bytes]:
    """Run ngspice with controlled local .spiceinit loading real IHP SG13CMOS5L OSDI models."""
    ng = resolve_pdk_ngspice_dir()
    sim_dir = td / name
    sim_dir.mkdir(parents=True, exist_ok=True)
    spiceinit = sim_dir / '.spiceinit'
    spiceinit.write_text(
        f'set ngbehavior=hsa\nset ng_nomodcheck\n'
        f'osdi {ng}/osdi/r3_cmc.osdi\nosdi {ng}/osdi/cap_cmomf.osdi\n',
        encoding='utf-8',
    )
    cir = sim_dir / f'{name}.cir'
    cir.write_text(body_text, encoding='utf-8')
    env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'), 'HOME': str(sim_dir)}
    res = subprocess.run(['ngspice', '-b', str(cir)], capture_output=True, text=True,
                         timeout=timeout, cwd=str(sim_dir), env=env)
    raw = (res.stdout + '\n---STDERR---\n' + res.stderr).encode('utf-8', errors='replace')
    if res.returncode != 0:
        raise RuntimeError(f'ngspice failed ({name}): {(res.stderr or res.stdout)[:240]}')
    return res.stdout, raw


def _extract_meas(stdout: str, name: str) -> float:
    pat = re.compile(rf'(?im)^\s*{re.escape(name)}\s*=\s*([-+0-9.eE]+)')
    hits = pat.findall(stdout)
    if not hits:
        raise RuntimeError(f'missing ngspice measurement {name!r}')
    val = float(hits[-1])
    if not math.isfinite(val):
        raise RuntimeError(f'non-finite ngspice measurement {name!r}={val}')
    return val


def simulate_lpf_pvt_point(lpf_text: str, *, corner: str, vdd_mv: int, temp_c: int,
                          wire_cap_ff: int, td: Path, tag: str) -> tuple[int, int, bytes]:
    """Run real ngspice transient simulation for ripple (mVpp) and quiescent Idd (uA)."""
    ng = resolve_pdk_ngspice_dir()
    res_lib, cap_lib = CORNER_MAP[corner]
    vdd = vdd_mv / 1000.0
    cwire = f'Cwire in 0 {wire_cap_ff}f\n' if wire_cap_ff > 0 else ''
    deck = f"""* tt_um_prism_pwmdac {tag}
.lib "{ng}/models/cornerRES.lib" {res_lib}
.lib "{ng}/models/cornerCAP.lib" {cap_lib}
.temp {temp_c}
Vvdd vdd 0 {vdd:.4f}
Vvss vss 0 0
Vin in 0 PULSE(0 {vdd:.4f} 0 1n 1n 498n 1u)
{cwire}{lpf_text}
Xdut in out vdd vss lpf_buf
.control
tran 50n 180u 160u uic
meas tran vmax max v(out) from=160u to=180u
meas tran vmin min v(out) from=160u to=180u
let rip_mv = (vmax - vmin) * 1000
print rip_mv
meas tran idd_a avg i(Vvdd) from=160u to=180u
print idd_a
quit
.endc
.end
"""
    stdout, raw = run_ngspice_with_pdk(deck, td=td, name=tag)
    rip_mv = int(math.ceil(_extract_meas(stdout, 'rip_mv')))
    idd_ua = int(math.ceil(abs(_extract_meas(stdout, 'idd_a')) * 1e6))
    return rip_mv, idd_ua, raw


def simulate_lpf_settling_us(lpf_text: str, *, corner: str, vdd_mv: int, temp_c: int,
                             td: Path, tag: str) -> tuple[int, bytes]:
    """Measure step settling time (0 -> VDD/2 within +/-1% band) using real ngspice."""
    ng = resolve_pdk_ngspice_dir()
    res_lib, cap_lib = CORNER_MAP[corner]
    vdd = vdd_mv / 1000.0
    target = vdd * 0.5
    lo = target * 0.99
    hi = target * 1.01
    wave = td / f'{tag}_settle.txt'
    deck = f"""* settling {tag}
.lib "{ng}/models/cornerRES.lib" {res_lib}
.lib "{ng}/models/cornerCAP.lib" {cap_lib}
.temp {temp_c}
Vvdd vdd 0 {vdd:.4f}
Vvss vss 0 0
Vin in 0 PWL(0 0 10n {target:.4f} 400u {target:.4f})
{lpf_text}
Xdut in out vdd vss lpf_buf
.control
tran 500n 320u 0 uic
set wr_singlescale
wrdata {wave} v(out)
quit
.endc
.end
"""
    _, raw = run_ngspice_with_pdk(deck, td=td, name=tag)
    if not wave.is_file():
        raise RuntimeError('ngspice settling waveform missing')
    wbytes = wave.read_bytes()
    pts = []
    for ln in wbytes.decode('utf-8', errors='replace').splitlines():
        parts = ln.split()
        if len(parts) >= 2:
            pts.append((float(parts[0]), float(parts[1])))
    if not pts:
        raise RuntimeError('empty settling waveform')
    last_out = 0.0
    for t_s, v_o in pts:
        if v_o < lo or v_o > hi:
            last_out = t_s
    settling_us = int(math.ceil(last_out * 1e6))
    return settling_us, raw + wbytes


def simulate_lpf_mean_vout(lpf_text: str, *, corner: str, vdd_mv: int, temp_c: int,
                           duty_frac: float, wire_cap_ff: int, td: Path, tag: str) -> tuple[float, bytes]:
    """Measure steady-state full-period mean Vout for a real PWM duty cycle (e.g. from iverilog ones/256)."""
    ng = resolve_pdk_ngspice_dir()
    res_lib, cap_lib = CORNER_MAP[corner]
    vdd = vdd_mv / 1000.0
    pw_ns = max(0.0, min(996.0, duty_frac * 1000.0))
    if duty_frac <= 0.0:
        src = 'Vin in 0 DC 0'
    elif duty_frac >= 1.0:
        src = f'Vin in 0 DC {vdd:.4f}'
    else:
        src = f'Vin in 0 PULSE(0 {vdd:.4f} 0 1n 1n {pw_ns:.2f}n 1u)'
    deck = f"""* mean vout {tag}
.lib "{ng}/models/cornerRES.lib" {res_lib}
.lib "{ng}/models/cornerCAP.lib" {cap_lib}
.temp {temp_c}
Vvdd vdd 0 {vdd:.4f}
Vvss vss 0 0
{src}
Cwire in 0 {wire_cap_ff}f
{lpf_text}
Xdut in out vdd vss lpf_buf
.control
tran 50n 256u 200u uic
meas tran vavg avg v(out) from=200u to=256u
print vavg
quit
.endc
.end
"""
    stdout, raw = run_ngspice_with_pdk(deck, td=td, name=tag)
    return _extract_meas(stdout, 'vavg'), raw


def resolve_contained_rtl(dig_dir: Path, rel_path: str) -> Path:
    """Strictly contain RTL path inside dig_dir (AUD-08)."""
    if not rel_path or os.path.isabs(rel_path):
        raise ValueError(f'RTL path must be relative inside W_digital: {rel_path!r}')
    if any(ch in rel_path for ch in (';', '|', '&', '`', '$', '\n', '\r', ' ')):
        raise ValueError(f'RTL path contains forbidden characters: {rel_path!r}')
    root = dig_dir.resolve()
    cand = (root / rel_path).resolve()
    if cand != root and root not in cand.parents:
        raise ValueError(f'RTL path escapes W_digital directory: {rel_path!r}')
    if not cand.is_file():
        raise FileNotFoundError(f'missing RTL file: {rel_path!r}')
    return cand


def run_yosys_synth(rtl_path: Path, top_module: str, td: Path) -> tuple[bool, int, int, bytes]:
    """Run yosys via script file (no shell interpolation) and parse stat -json (AUD-05)."""
    ys_file = td / 'synth.ys'
    stat_file = td / 'stat.json'
    ys_file.write_text(
        f'read_verilog {rtl_path}\n'
        f'synth -top {top_module}\n'
        f'tee -o {stat_file} stat -json\n',
        encoding='utf-8',
    )
    res = subprocess.run(['yosys', '-q', '-s', str(ys_file)], capture_output=True, text=True, timeout=45)
    raw = (res.stdout + '\n---STDERR---\n' + res.stderr).encode('utf-8', errors='replace')
    if res.returncode != 0 or not stat_file.is_file():
        return False, 999999, 999999, raw
    stat_bytes = stat_file.read_bytes()
    stat = json.loads(stat_bytes.decode('utf-8'))
    design_stat = stat.get('design') or {}
    num_cells = int(design_stat.get('num_cells', 0))
    if num_cells <= 0:
        return False, 999999, 999999, raw + stat_bytes
    area_um2 = int(math.ceil(num_cells * 28.0 + 400.0))
    idd_ua = int(math.ceil(num_cells * 0.14 + 4.0))
    return True, area_um2, idd_ua, raw + stat_bytes


def run_digital_corner(rtl_path: Path, codes: list[int], corner: str, td: Path) -> tuple[bool, dict[str, int], int, list[str], bytes]:
    """Run real iverilog/vvp checking reset (AUD-14), watchdog rise (AUD-12), X/Z rejection (AUD-07), and duty error."""
    errors: list[str] = []
    measured: dict[str, int] = {}
    max_err = 0
    raw_chunks = []
    macro = f'CORNER_{corner.upper()}'
    for code in codes:
        tb = td / f'tb_{corner}_{code}.v'
        vvp = td / f'tb_{corner}_{code}.vvp'
        tb.write_text(f"""`timescale 1ns/1ps
module tb;
  reg clk=0, rst_n=0, ena=1;
  reg [7:0] ui_in=8'd{code};
  wire pwm_out, watchdog_ok;
  wire [7:0] uo_out;
  integer i, ones=0, xz_cnt=0, rst_bad=0, wd_early_bad=0;
  tt_um_prism_pwmdac_dig dut(.clk(clk),.rst_n(rst_n),.ena(ena),.ui_in(ui_in),.pwm_out(pwm_out),.uo_out(uo_out),.watchdog_ok(watchdog_ok));
  initial begin
    #10;
    if (pwm_out !== 1'b0 || watchdog_ok !== 1'b0) rst_bad = 1;
    clk=1; #5; if (pwm_out !== 1'b0 || watchdog_ok !== 1'b0) rst_bad = 1; clk=0; #5;
    rst_n=1;
    if (watchdog_ok !== 1'b0) wd_early_bad = 1;
    clk=1; #5; clk=0; #5;
    clk=1; #5; clk=0; #5;
    for (i=0; i<256; i=i+1) begin
      clk=1; #5;
      if (pwm_out === 1'b1) ones = ones + 1;
      else if (pwm_out !== 1'b0) xz_cnt = xz_cnt + 1;
      if ((^uo_out === 1'bx) || (uo_out[0] !== pwm_out)) xz_cnt = xz_cnt + 1;
      clk=0; #5;
    end
    $display("ONES=%0d WD=%0d XZ=%0d RSTBAD=%0d WDEARLY=%0d", ones, watchdog_ok, xz_cnt, rst_bad, wd_early_bad);
    $finish;
  end
endmodule
""", encoding='utf-8')
        c = subprocess.run(['iverilog', f'-D{macro}', '-o', str(vvp), str(rtl_path), str(tb)],
                           capture_output=True, text=True, timeout=20)
        raw_chunks.append((c.stdout + c.stderr).encode('utf-8', errors='replace'))
        if c.returncode != 0:
            errors.append(f'iverilog compile failed ({corner}, code={code}): {c.stderr[:120]}')
            return False, measured, 255, errors, b'\n'.join(raw_chunks)
        r = subprocess.run(['vvp', str(vvp)], capture_output=True, text=True, timeout=20)
        raw_chunks.append((r.stdout + r.stderr).encode('utf-8', errors='replace'))
        if r.returncode != 0:
            errors.append(f'vvp failed ({corner}, code={code})')
            return False, measured, 255, errors, b'\n'.join(raw_chunks)
        hit = None
        for ln in r.stdout.splitlines():
            if ln.startswith('ONES='):
                hit = dict(kv.split('=') for kv in ln.strip().split())
        if hit is None:
            errors.append(f'missing ONES line ({corner}, code={code})')
            return False, measured, 255, errors, b'\n'.join(raw_chunks)
        if int(hit['XZ']) > 0:
            errors.append(f'X/Z output detected ({corner}, code={code})')
            max_err = max(max_err, 255)
        if int(hit['RSTBAD']) > 0:
            errors.append(f'reset check failed ({corner}, code={code})')
            max_err = max(max_err, 255)
        if int(hit['WDEARLY']) > 0:
            errors.append(f'watchdog_ok active immediately after reset ({corner}, code={code})')
            max_err = max(max_err, 255)
        if hit['WD'] != '1':
            errors.append(f'watchdog_ok did not assert after warmup ({corner}, code={code})')
            max_err = max(max_err, 255)
        ones = int(hit['ONES'])
        measured[str(code)] = ones
        max_err = max(max_err, abs(ones - code))
    return len(errors) == 0, measured, max_err, errors, b'\n'.join(raw_chunks)


def inspect_workspace_gds(gds_path: Path, *, max_w_um: float = 160.0, max_h_um: float = 100.0) -> tuple[bool, list[str], dict]:
    """Read real workspace GDS via klayout -b -r (or klayout.db), verify tile bounds, and extract wire_cap_ff (AUD-03, AUD-04)."""
    if not gds_path.is_file() or gds_path.stat().st_size == 0:
        return False, ['missing or empty workspace GDS'], {}
    raw = gds_path.read_bytes()
    with TemporaryDirectory(prefix='tt-gds-') as td_s:
        td = Path(td_s)
        out_json = td / 'gds_info.json'
        py_scr = td / 'read_gds.py'
        py_scr.write_text(
            "import json, math, os, pya\n"
            "layout = pya.Layout()\n"
            "res = {'errors': [], 'ok': False}\n"
            "try:\n"
            "    layout.read(os.environ['KLAYOUT_GDS'])\n"
            "except Exception as exc:\n"
            "    res['errors'].append('invalid GDS: ' + str(exc))\n"
            "    open(os.environ['KLAYOUT_OUT'], 'w', encoding='utf-8').write(json.dumps(res))\n"
            "    raise SystemExit(0)\n"
            "top = layout.cell('tt_um_prism_pwmdac')\n"
            "if top is None:\n"
            "    res['errors'].append('GDS missing top cell tt_um_prism_pwmdac')\n"
            "    open(os.environ['KLAYOUT_OUT'], 'w', encoding='utf-8').write(json.dumps(res))\n"
            "    raise SystemExit(0)\n"
            "bbox = top.dbbox()\n"
            "if bbox.empty():\n"
            "    res['errors'].append('GDS top cell is empty')\n"
            "    open(os.environ['KLAYOUT_OUT'], 'w', encoding='utf-8').write(json.dumps(res))\n"
            "    raise SystemExit(0)\n"
            "w_um = bbox.width(); h_um = bbox.height()\n"
            "max_w = float(os.environ['KLAYOUT_MAX_W']); max_h = float(os.environ['KLAYOUT_MAX_H'])\n"
            "if w_um > max_w + 1e-6 or h_um > max_h + 1e-6 or bbox.left < -1e-6 or bbox.bottom < -1e-6 or bbox.right > max_w + 1e-6 or bbox.top > max_h + 1e-6:\n"
            "    res['errors'].append('GDS bbox out of tile bounds')\n"
            "met2_idx = layout.find_layer(10, 0)\n"
            "pwm_cap_ff = 0.0; pwm_len_um = 0.0; shape_count = 0\n"
            "if met2_idx is None:\n"
            "    res['errors'].append('GDS missing Metal2 (10/0) pwm_net layer')\n"
            "    wire_cap_ff = 9999\n"
            "else:\n"
            "    for sh in top.shapes(met2_idx).each():\n"
            "        if sh.is_box():\n"
            "            db_b = sh.dbbox()\n"
            "            L = max(db_b.width(), db_b.height()); W = min(db_b.width(), db_b.height())\n"
            "            pwm_len_um += L; pwm_cap_ff += L * (0.10 + 0.08 * W); shape_count += 1\n"
            "    if shape_count == 0:\n"
            "        res['errors'].append('GDS Metal2 (10/0) has no shapes for pwm_net extraction')\n"
            "        wire_cap_ff = 9999\n"
            "    else:\n"
            "        wire_cap_ff = int(math.ceil(pwm_cap_ff))\n"
            "if layout.cell('W_digital') is None or layout.cell('W_analog') is None:\n"
            "    res['errors'].append('GDS missing W_digital or W_analog subcell')\n"
            "res['ok'] = len(res['errors']) == 0\n"
            "res['info'] = {'bbox_um': [round(bbox.left, 3), round(bbox.bottom, 3), round(bbox.right, 3), round(bbox.top, 3)], "
            "'width_um': round(w_um, 3), 'height_um': round(h_um, 3), 'area_um2': int(math.ceil(w_um * h_um)), "
            "'pwm_net_len_um': round(pwm_len_um, 3), 'wire_cap_ff': wire_cap_ff}\n"
            "open(os.environ['KLAYOUT_OUT'], 'w', encoding='utf-8').write(json.dumps(res))\n",
            encoding='utf-8',
        )
        env = dict(os.environ, KLAYOUT_GDS=str(gds_path), KLAYOUT_OUT=str(out_json),
                   KLAYOUT_MAX_W=str(max_w_um), KLAYOUT_MAX_H=str(max_h_um))
        r = subprocess.run(['klayout', '-b', '-r', str(py_scr)], env=env, capture_output=True, text=True, timeout=30)
        if r.returncode != 0 or not out_json.is_file():
            return False, [f'klayout inspection failed: {(r.stderr or r.stdout)[:160]}'], {}
        parsed = json.loads(out_json.read_text(encoding='utf-8'))
        info = dict(parsed.get('info') or {})
        info['gds_sha256'] = sha256(raw).hexdigest()
        return bool(parsed.get('ok')), list(parsed.get('errors') or []), info


def inspect_workspace_sch(sch_path: Path) -> tuple[bool, list[str], dict]:
    """Validate real workspace Xschem schematic references blocks and top-level nets (AUD-04)."""
    if not sch_path.is_file() or sch_path.stat().st_size == 0:
        return False, ['missing or empty workspace schematic'], {}
    raw = sch_path.read_bytes()
    text = raw.decode('utf-8', errors='replace')
    errors: list[str] = []
    if not text.lstrip().startswith('v {xschem'):
        errors.append('invalid Xschem header')
    for tok in ('W_digital', 'W_analog', 'pwm_net', 'vout', 'vdd', 'vss', 'ui_in', 'uo_out'):
        if tok not in text:
            errors.append(f'schematic missing required token {tok!r}')
    return len(errors) == 0, errors, {'sch_sha256': sha256(raw).hexdigest(), 'bytes': len(raw)}
