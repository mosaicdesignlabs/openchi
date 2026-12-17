# openchi

Native Python driver for **CH Instruments 1000-series multi-channel
potentiostats** (developed on a CHI1030D). It talks to the instrument directly
over its USB serial port: no vendor software, no Windows, no macro files. It
runs on a Raspberry Pi with nothing but the standard library.

> **Unverified software.** It has been tested on one instrument, a CHI1030D,
> and that testing has been limited. Check its results against the vendor
> software before you rely on them. Not for clinical or diagnostic use.

> Unofficial. Not affiliated with or endorsed by CH Instruments, Inc. "CH
> Instruments" and "CHI" are their trademarks, used here only to say which
> hardware this works with.

## Why

CH Instruments potentiostats are popular, high-performance lab instruments.
Their control software is a 32-bit Windows program, run from its GUI or from
macro files. Elsewhere the vendor's only route is running that program under
Wine, which they describe as a beta. That makes it hard to put a CHI in an
automated experiment: a Python loop that decides the next run from the last
one, on a small Linux computer next to the cell.

openchi is part of [Mosaic Design Labs](https://mosaicdesignlabs.com)' work
on open science and experimental automation. It drives the instrument
directly, so scripts run anywhere Python does and the whole experiment can be
written down and rerun.
[Hard Potato](https://github.com/jrlLAB/hardpotato) takes the other route: it
writes CHI macro files and runs the vendor program on Windows.

## Install

openchi is not on PyPI yet. Until it is, install it from GitHub:

```bash
pip install git+https://github.com/mosaicdesignlabs/openchi            # Linux / macOS: standard library only
pip install "openchi[serial] @ git+https://github.com/mosaicdesignlabs/openchi"  # Windows: uses pyserial
```

## Use

```python
from openchi import Potentiostat, SWV, CV, DPV, IT

with Potentiostat("/dev/ttyUSB0") as pot:
    print(pot.identify().serial)

    swv = pot.run(SWV(ei=-0.15, ef=-0.45, incre=0.001, amp=0.05, freq=100),
                  channels=[1, 2], sensitivity=1e-5, quiet_time=2)
    swv.to_csv("swv.csv")              # E, i1_diff, i1_fwd, i1_rev, i2_diff, ...

    cv = pot.run(CV(ei=0, eh=0.4, el=-0.4, scan_rate=0.1, segments=2),
                 channels=[1, 2], sensitivity=1e-5,
                 on_point=lambda k, p: print(k, p["E"], p["i1"]))
    df = cv.to_dataframe()             # needs pandas
```

From the shell:

```bash
openchi /dev/ttyUSB0 identify
openchi /dev/ttyUSB0 swv --ei -0.15 --ef -0.45 --amp 0.05 --freq 100 \
    --channels 1,2 --sensitivity 1e-5 --csv swv.csv
openchi /dev/ttyUSB0 cv --ei 0 --eh 0.4 --el -0.4 --dry-run   # print frames, send nothing
```

## Techniques

| Class | Technique | Output columns per channel *c* |
|---|---|---|
| `SWV` | Square-wave voltammetry | `ic_diff`, `ic_fwd`, `ic_rev` vs `E` |
| `DPV` | Differential pulse voltammetry | `ic_diff`, `ic_base`, `ic_pulse` vs `E` |
| `NPV` | Normal pulse voltammetry | `ic` vs `E` |
| `CV` | Cyclic voltammetry | `ic` vs `E` |
| `LSV` | Linear sweep voltammetry | `ic` vs `E` |
| `IT` | Amperometric i-t | `ic` vs `t` |
| `CA` | Chronoamperometry | `ic` vs `t` |
| `CC` | Chronocoulometry | `qc`, `ic` vs `t` |
| `OCP` | Open-circuit potential (channel 1) | `E1` vs `t` |

Parameters and defaults follow the vendor software's names where practical:
`help(SWV)` or `openchi PORT swv --help` lists them.

Channels 1-8 share one reference and counter electrode. Every run includes
channel 1. `sensitivity` is the current range in A/V, either one value or a
`{channel: A/V}` mapping.

## How far to trust it

The checks below are against recordings. Runs on a live instrument have been
few: one CHI1030D and one test cell.

Every frame the driver sends is checked, byte for byte, against what the
vendor software sends for the same parameters. Every decoded number is checked
against the vendor software's own export. `tests/fixtures/` holds 99
recorded runs across all nine techniques, and `pytest` replays all of them
against a simulated instrument. Another test checks that, across a sweep of
parameters, the driver only ever sends commands the vendor software was
recorded sending:

```bash
pip install -e ".[test]" && pytest
```

Where the vendor software switches to a read-out mode the driver has not
reproduced, the driver raises `NotImplementedError` instead of guessing.
Parameters inside a reproduced mode but between recorded values run with an
`UnverifiedWarning`.

Known limits in 0.1:

- **The 1e-4 A/V range reads about 1.3% high**, and 1e-3 A/V probably does
  too. The vendor applies a gain it measures at connect, and that measurement
  is not reproduced yet. 1e-5 to 1e-7 A/V match.
- **Some read-out modes are refused:**
  - single-channel i-t between 10 and 100 ms sample intervals;
  - single-channel CA and CC between 1 and 10 ms;
  - multi-channel sweeps other than 0.01 V/s or 0.02-1 V/s;
  - single-channel sweeps outside 0.02-0.1 V/s.

  The vendor software changes mode inside these ranges, and the switch point
  hasn't been recorded yet.
- **Per-channel bias potentials (E2-E8) are always 0.** i-t on channel 1 uses
  the same mechanism, so it is implemented and checked for that channel only.
- **Only the CHI1030D has been tested.** Other 1000-series models should
  differ only in the model byte of the handshake. Please open an issue with a
  capture if you have one.
- **The driver never writes to the instrument's EEPROM** and never runs the
  vendor's self-calibration. It has no code path that could.

## Protocol

[`docs/protocol.md`](docs/protocol.md) describes the serial protocol: the
handshake, framing, technique blocks, encoders and data stream. It was worked
out for interoperability. We recorded the traffic between the vendor's
software and an instrument we were using, and examined how that software
computes the values it sends. This repository contains no vendor code,
binaries or documentation.

## License

MIT. See [LICENSE](LICENSE). Maintained by [Mosaic Design Labs](https://mosaicdesignlabs.com).
