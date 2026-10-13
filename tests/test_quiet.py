"""The quiet time: readings are kept with their times, and a stop ends it early."""
from __future__ import annotations

import json
import os
import struct
import time

from openchi import SWV, Potentiostat
from test_captures import cal_fixture, simulate

HERE = os.path.dirname(__file__)


def _sim():
    fx = json.load(open(os.path.join(HERE, "fixtures", "s01_base.json")))
    table, trims = cal_fixture()
    sim = simulate(fx, table, trims)
    inner = sim.handler

    def handler(cmd, words):
        if cmd == 0x07:
            return struct.pack("<I", 32768 * words[1])
        return inner(cmd, words)

    sim.handler = handler
    return fx, sim


def _swv(fx):
    m = fx["macro"]
    return SWV(float(m["ei"]), float(m["ef"]), float(m["incre"]), float(m["amp"]), float(m["freq"]))


def test_quiet_trace_is_recorded():
    fx, sim = _sim()
    seen = []
    with Potentiostat(sim) as pot:
        res = pot.run(_swv(fx), channels=fx["macro"]["chans"], sensitivity=1e-5, quiet_time=0.05,
                      on_quiet=lambda t, i: seen.append((t, i)))
    trace = res.meta["quiet_trace"]
    assert trace and len(trace) == len(seen)
    assert all(b[0] >= a[0] for a, b in zip(trace, trace[1:]))
    assert res.meta["quiet_current"] == trace[-1][1]
    assert len(res) > 0


def test_stop_during_quiet_skips_the_scan():
    fx, sim = _sim()
    t0 = time.monotonic()
    with Potentiostat(sim) as pot:
        res = pot.run(_swv(fx), channels=fx["macro"]["chans"], sensitivity=1e-5, quiet_time=30,
                      should_stop=lambda: time.monotonic() - t0 > 0.05)
    assert time.monotonic() - t0 < 5
    assert len(res) == 0
    assert 0x16 not in [c for c, _ in sim.frames]
