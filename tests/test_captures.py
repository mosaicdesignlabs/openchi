"""Replay recorded vendor-software runs against the driver.

Each fixture holds the frames the vendor software sent for one run, the
instrument's data stream, and the vendor's exported numbers. The driver must
send the same frames for the same parameters and decode the stream to the
same numbers (to the export's four significant digits).
"""
from __future__ import annotations

import glob
import json
import os
import warnings

import pytest

from openchi import CA, CC, CV, DPV, IT, LSV, NPV, OCP, SWV, Calibration, Potentiostat, SimulatedInstrument

HERE = os.path.dirname(__file__)
FIX = sorted(p for p in glob.glob(os.path.join(HERE, "fixtures", "*.json")) if not p.endswith("calibration.json"))

#: Words the vendor software leaves over from whatever technique ran before;
#: the instrument ignores them for this technique, and the driver sends 0.
STALE = {0x1A: {2, 3, 4, 5}, 0x1D: {2, 3, 4, 5}, 0x10: {2, 3}, 0x0D: {2, 3}}

#: Runs outside what the driver reproduces: the vendor software coerced the
#: parameters, or used a read-out mode not yet characterised. The driver
#: must refuse these rather than guess.
REFUSED = {"c19_si05", "c23_si15", "c22_v2", "c17_ch1v1"}


def cal_fixture():
    c = json.load(open(os.path.join(HERE, "fixtures", "calibration.json")))
    return bytes.fromhex(c["table"]), bytes.fromhex(c["trims"])


def technique(m):
    f = lambda k, d=None: float(m[k]) if k in m else d  # noqa: E731
    tech = m["tech"]
    if tech == "swv":
        return SWV(f("ei"), f("ef"), f("incre"), f("amp"), f("freq"))
    if tech == "cv":
        return CV(f("ei"), f("eh"), f("el"), f("v"), int(f("cl")), f("si"),
                  "positive" if m.get("pn", "p") == "p" else "negative")
    if tech == "lsv":
        return LSV(f("ei"), f("ef"), f("v"), f("si"))
    if tech == "dpv":
        return DPV(f("ei"), f("ef"), f("incre"), f("pw"), f("sw"), f("prod"), amplitude=f("amp"))
    if tech == "npv":
        return NPV(f("ei"), f("ef"), f("incre"), f("pw"), f("sw"), f("prod"))
    if tech == "i-t":
        return IT(f("ei"), f("si"), f("st"))
    if tech == "ca":
        return CA(f("ei"), f("eh"), f("el"), int(f("cl")), f("pw"), f("si"),
                  "positive" if m.get("pn", "p") == "p" else "negative")
    if tech == "cc":
        return CC(f("ei"), f("ef"), int(f("cl")), f("pw"), f("si"))
    if tech == "ocpt":
        return OCP(f("si"), f("st"))
    pytest.skip(f"no driver for {tech}")


def sensitivities(m):
    sens = {c: 1e-6 for c in range(1, 9)}
    if "sens" in m:
        sens[1] = float(m["sens"])
    return sens


def simulate(fx, table, trims):
    stream = bytes.fromhex(fx["stream"])

    def handler(cmd, words):
        if cmd == 0x70:
            addr, n = words
            if (addr, n) == (0, 168):
                return table
            if (addr, n) == (0xF0, 16):
                return trims
            if addr == 0xF0:
                return trims[:n]
            if addr == 0xF8:
                return trims[8:8 + n]
            return table[:n]
        if cmd == fx["block_cmd"]:
            return stream
        return b""

    return SimulatedInstrument(handler)


def vendor_column(hdr, name, nch):
    for h in ((f"{name}/A",) if nch > 1 else ("Current/A", "Diff(i/A)", f"{name}/A")):
        if h in hdr:
            return hdr.index(h)
    raise KeyError(name)


#: Known gaps, each with the reason.
XFAIL = {
    "s12_sens4": "1e-4 A/V reads 1.3% high: the vendor applies a range gain it measures at connect",
}


def _param(p):
    name = os.path.basename(p)[:-5]
    marks = [pytest.mark.xfail(reason=XFAIL[name], strict=True)] if name in XFAIL else []
    return pytest.param(p, id=name, marks=marks)


@pytest.mark.parametrize("path", [_param(p) for p in FIX])
def test_capture(path):
    fx = json.load(open(path))
    m = fx["macro"]
    table, trims = cal_fixture()
    sim = simulate(fx, table, trims)
    if fx["name"] in REFUSED:
        with pytest.raises((ValueError, NotImplementedError)):
            Potentiostat(sim).plan(technique(m), m["chans"], sensitivities(m))
        return
    t = technique(m)
    chans = m["chans"] if fx["macro"]["tech"] != "ocpt" else [1]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pot = Potentiostat(sim)
        pot.read_calibration()
        sim.frames.clear()
        res = pot.run(t, channels=chans, sensitivity=sensitivities(m), quiet_time=0)

    sent = [(c, w) for c, w in sim.frames if c not in (0x70, 0x3E, 0x07)]
    want = [(c, list(w)) for c, w in fx["frames"]]
    stale = STALE.get(fx["block_cmd"], set())
    norm = lambda fr: [(c, [0 if (c == fx["block_cmd"] and i in stale) else x for i, x in enumerate(w)])  # noqa: E731
                       for c, w in fr]
    assert norm(sent) == norm(want), f"frames differ:\n sent {sent}\n want {want}"

    hdr, rows = fx["vendor_header"], fx["vendor_rows"]
    n = min(len(rows), len(res))
    assert n >= len(rows) - 1 and n > 0
    for c, ours, col, tol_abs in comparisons(t.name, res, hdr, len(rows[0])):
        for k in range(n):
            ref = rows[k][col]
            assert abs(ours[k] - ref) <= abs(ref) * 5e-4 + tol_abs, (
                f"ch{c} {hdr[col]} point {k}: {ours[k]:.5g} vs vendor {ref:.5g}")
    x = res["E"] if "E" in res.columns else res["t"]
    assert all(abs(a - r[0]) <= 1e-6 + abs(r[0]) * 5e-4 for a, r in zip(x[:n], rows))


def comparisons(name, res, hdr, row_len):
    """(channel, our values, vendor column, absolute tolerance) to check.

    The vendor export reports channels >= 2 of DPV as (base + pulse) / 2 rather
    than the difference, and in two-channel i-t puts an unlabelled zero column
    before channel 2 (rows one longer than the header)."""
    nch = len(res.channels)
    out = []
    for c in res.channels:
        tol = 10 / 32768 * res.sensitivity[c] * 0.6
        if name == "OCP":
            out.append((c, res["E1"], hdr.index("Potential/V"), 6e-5))
        elif name == "SWV":
            for tag, single in (("fwd", "For(i/A)"), ("rev", "Rev(i/A)")):
                col = hdr.index(single) if nch == 1 else hdr.index(f"i{c}{tag[0]}/A")
                out.append((c, res[f"i{c}_{tag}"], col, tol))
        elif name == "CC":
            col = hdr.index(f"Q{c}/C") if nch > 1 else hdr.index("Charge/C")
            out.append((c, res[f"q{c}"], col, tol * 1e-3 * len(res)))
        elif name == "DPV":
            ours = res[f"i{c}_diff"] if c == 1 else [(a + b) / 2 for a, b in zip(res[f"i{c}_base"],
                                                                                 res[f"i{c}_pulse"])]
            out.append((c, ours, vendor_column(hdr, f"i{c}", nch), tol))
        else:
            col = vendor_column(hdr, f"i{c}", nch)
            if name == "i-t" and c > 1 and row_len > len(hdr):
                col += 1
            out.append((c, res[f"i{c}"], col, tol))
    return out


def test_calibration_fixture():
    table, trims = cal_fixture()
    cal = Calibration.from_eeprom(table, trims)
    assert len(cal.offset_dac) == 8
    assert 0.9 < cal.gain < 1.1
