"""Command line: ``openchi PORT identify | calibration | <technique> [params]``.

    openchi /dev/ttyUSB0 identify
    openchi /dev/ttyUSB0 swv --ei -0.15 --ef -0.45 --amp 0.05 --freq 100 \\
        --channels 1,2 --sensitivity 1e-5 --csv swv.csv
    openchi /dev/ttyUSB0 cv --ei 0 --eh 0.4 --el -0.4 --scan-rate 0.1 --dry-run
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import typing

from . import CA, CC, CV, DPV, IT, LSV, NPV, OCP, SWV, Potentiostat
from .instrument import plan_run

TECHNIQUES = {"swv": SWV, "dpv": DPV, "npv": NPV, "cv": CV, "lsv": LSV, "it": IT, "ca": CA, "cc": CC, "ocp": OCP}


def _add_params(p: argparse.ArgumentParser, cls) -> None:
    hints = typing.get_type_hints(cls)
    for f in dataclasses.fields(cls):
        typ = hints[f.name]
        kw: dict = {"dest": f.name, "type": typ if typ in (int, float) else str}
        if f.default is dataclasses.MISSING:
            kw["required"] = True
        else:
            kw["default"] = f.default
            kw["help"] = f"default {f.default}"
        p.add_argument("--" + f.name.replace("_", "-"), **kw)


def _summary(cls) -> str:
    text = " ".join((cls.__doc__ or "").split())
    return text.split(". ")[0].rstrip(".")


def main(argv=None) -> int:
    try:
        return _main(argv)
    except (ValueError, NotImplementedError) as e:
        print(f"openchi: {e}", file=sys.stderr)
        return 2


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="openchi", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", help="serial port, e.g. /dev/ttyUSB0 or COM3")
    ap.add_argument("--model", default="1030D")
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("identify", help="print the instrument's serial number")
    sub.add_parser("calibration", help="print the calibration read from the instrument")
    for name, cls in TECHNIQUES.items():
        p = sub.add_parser(name, help=_summary(cls))
        _add_params(p, cls)
        p.add_argument("--channels", default="1", help="comma-separated, e.g. 1,2 (default 1)")
        p.add_argument("--sensitivity", type=float, default=1e-6, help="A/V (default 1e-6)")
        p.add_argument("--quiet-time", type=float, default=2.0, help="s (default 2)")
        p.add_argument("--filter", type=int, default=None, help="low-pass setting; default automatic")
        p.add_argument("--csv", help="write the data here (default: stdout)")
        p.add_argument("--json", help="write data plus run metadata here")
        p.add_argument("--dry-run", action="store_true", help="print the frames, send nothing")
    a = ap.parse_args(argv)
    err = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731

    if a.op in TECHNIQUES:
        cls = TECHNIQUES[a.op]
        tech = cls(**{f.name: getattr(a, f.name) for f in dataclasses.fields(cls)})
        chans = [int(c) for c in a.channels.split(",")]
        if a.dry_run:
            pl = plan_run(tech, chans, a.sensitivity, a.filter)
            for cmd, w in pl.prerun + [(pl.block_cmd, pl.block)] + pl.postrun:
                print(f"{cmd:#04x} {w}")
            print(f"# {pl.npts} points, {pl.bytes_per_point} bytes each, N={pl.n}", file=sys.stderr)
            return 0

    with Potentiostat(a.port, model=a.model) as pot:
        if a.op == "identify":
            print(pot.identify().serial)
            return 0
        cal = pot.read_calibration()
        if a.op == "calibration":
            print(json.dumps(cal.to_dict(), indent=1))
            return 0
        pot.identify()
        res = pot.run(tech, channels=chans, sensitivity=a.sensitivity, quiet_time=a.quiet_time,
                      filter=a.filter,
                      on_point=lambda k, v: err(f"point {k + 1}") if (k + 1) % 50 == 0 else None)
        text = res.to_csv(a.csv)
        if not a.csv:
            sys.stdout.write(text)
        else:
            err(f"wrote {len(res)} points to {a.csv}")
        if a.json:
            open(a.json, "w").write(res.to_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
