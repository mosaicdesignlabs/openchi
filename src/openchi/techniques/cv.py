"""Cyclic and linear sweep voltammetry."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..encoding import DAC_LSB_V, PROC_TIME_S, adc_plan, dac_code, f32, timer
from .base import (Plan, RunSetup, Technique, check_positive, check_potential, enables, standard_postrun,
                   standard_prerun)


def _auto_filter(v: float) -> int:
    return 8 - int(math.log10(f32(v) * 2000.0) + 0.999)


def _tick(v: float) -> float:
    """The ramp advances one DAC LSB (0.1 mV) per tick."""
    return f32(DAC_LSB_V / v)


SINGLE_STEP_V = 1e-3   # single-channel sweeps always read once per mV


def _whole_mv(si: float) -> int:
    k = int(round(si / 1e-3))
    if k < 1 or abs(k * 1e-3 - si) > 1e-9:
        raise ValueError("sample_interval must be a whole number of mV (the vendor software rounds others)")
    return k


def _regime(v: float, multiplexed: bool) -> str:
    """The instrument reads sweeps differently by scan rate. Only the regimes
    reproduced byte-for-byte from vendor captures are allowed."""
    if multiplexed:
        if 0.02 - 1e-12 <= v <= 1.0 + 1e-12:
            return "raw"
        if abs(v - 0.01) < 1e-12:
            return "summed"
    elif 0.02 - 1e-12 <= v <= 0.1 + 1e-12:
        return "summed"
    raise NotImplementedError(
        f"{'multi' if multiplexed else 'single'}-channel sweeps at {v} V/s are not characterised yet "
        f"(supported: {'0.01 or 0.02-1' if multiplexed else '0.02-0.1'} V/s)")


def _slots(channels: list[int]) -> tuple[list[int], int]:
    """Multiplexer slot table for raw sweeps: 8 slots shared evenly."""
    per = 8 // len(channels)
    table = [c for c in channels for _ in range(per)]
    return table + [0] * (8 - len(table)), 129 * per


def _tick_log(tick: float) -> int:
    return int(math.log10(tick / 1e-8) + 1e-4) + 1


def _path(ei: float, first: float, second: float, si: float, n1: int, n2: int, segments: int) -> list[float]:
    out, e, d = [], ei, (1 if first >= ei else -1)
    seg_len = [n1] + [n2] * (segments - 1)
    for s, n in enumerate(seg_len):
        for k in range(n):
            out.append(round(e + d * k * si, 6))
        e = first if s == 0 else (second if s % 2 == 1 else first)
        d = -d
    return out


def _columns(plan: Plan, raw):
    g = plan.extra.get("group", 1)
    cols = {}
    for j, c in enumerate(plan.channels):
        hw = [plan.amps(p[0][j], j) for p in raw]
        cols[f"i{c}"] = [sum(hw[k:k + g]) / g for k in range(0, len(hw) - g + 1, g)]
    return cols


@dataclass
class CV(Technique):
    """Cyclic voltammetry: start at ``ei``, sweep to the first vertex, then
    between ``eh`` and ``el`` for ``segments`` segments in total.

    initial_direction: "positive" sweeps toward ``eh`` first, "negative"
    toward ``el``. scan_rate in V/s; sample_interval in V.
    """

    ei: float
    eh: float
    el: float
    scan_rate: float = 0.1
    segments: int = 2
    sample_interval: float = 0.001
    initial_direction: str = "positive"

    name = "CV"

    def __post_init__(self):
        for k in ("ei", "eh", "el"):
            check_potential(k, getattr(self, k))
        check_positive(scan_rate=self.scan_rate, sample_interval=self.sample_interval)
        if self.eh <= self.el:
            raise ValueError("eh must be above el")
        if not self.el <= self.ei <= self.eh:
            raise ValueError("ei must lie between el and eh")
        if self.segments < 1:
            raise ValueError("segments must be at least 1")
        if self.initial_direction not in ("positive", "negative"):
            raise ValueError("initial_direction must be 'positive' or 'negative'")

    @property
    def _up(self) -> bool:
        return self.initial_direction == "positive"

    def _counts(self) -> tuple[int, int, int]:
        si = self.sample_interval
        first = self.eh if self._up else self.el
        n1 = int(round(abs(first - self.ei) / si))
        n2 = int(round((self.eh - self.el) / si))
        return n1, n2, n1 + (self.segments - 1) * n2

    def unverified(self, channels):
        out = []
        if len(channels) == 1 and abs(self.scan_rate - 0.1) > 1e-12:
            out.append(f"single-channel sweep at {self.scan_rate} V/s: only 0.1 V/s has been checked")
        if len(channels) > 3 or channels != list(range(1, len(channels) + 1)):
            out.append(f"sweep on channels {channels}: only channels 1-2 and 1-3 have been checked")
        return out

    def plan(self, s: RunSetup) -> Plan:
        return _plan_sweep(self, s, self.ei, self.eh, self.el, self._up, self.segments, *self._counts())


@dataclass
class LSV(Technique):
    """Linear sweep voltammetry from ``ei`` to ``ef``."""

    ei: float
    ef: float
    scan_rate: float = 0.1
    sample_interval: float = 0.001

    name = "LSV"

    def __post_init__(self):
        check_potential("ei", self.ei)
        check_potential("ef", self.ef)
        check_positive(scan_rate=self.scan_rate, sample_interval=self.sample_interval)
        if abs(self.ef - self.ei) < 0.01:
            raise ValueError("ei and ef must be at least 10 mV apart")

    def unverified(self, channels):
        return CV.unverified(self, channels)  # type: ignore[arg-type]

    def plan(self, s: RunSetup) -> Plan:
        n = int(round(abs(self.ef - self.ei) / self.sample_interval))
        up = self.ef > self.ei
        hi, lo = (self.ef, self.ei) if up else (self.ei, self.ef)
        return _plan_sweep(self, s, self.ei, hi, lo, up, 1, n, n, n)


def _plan_sweep(t, s: RunSetup, ei, eh, el, up, segments, n1, n2, total) -> Plan:
    si, v = t.sample_interval, t.scan_rate
    mv = _whole_mv(si)
    regime = _regime(v, s.multiplexed)
    tick = _tick(v)
    reload, pre, mult = timer(tick)
    f = _auto_filter(v) if s.filter is None else s.filter
    first, second = (eh, el) if up else (el, eh)
    x = _path(ei, first, second, si, n1, n2, segments)
    prerun = standard_prerun(s, ei, f)
    if s.multiplexed:
        w = [0] * 48
        if regime == "raw":
            w[15], n, width = 0x52, 1, 2
            w[32], w[33] = 1, _tick_log(tick)
        else:
            n = int((tick - 3 * PROC_TIME_S) / 2e-6)
            w[15], width = 0x54, 4
            w[32], w[33] = n, 0
        w[16:24] = enables(s.channels)
        w[24:32], w[39] = _slots(s.channels)
        w[35], w[36] = segments, 1 if up else 0
        w[40] = -10
        w[2], w[3] = 1, mv
        cmd = 0x0F
    else:
        group = int(round(si / SINGLE_STEP_V))
        if group < 1 or abs(group * SINGLE_STEP_V - si) > 1e-9:
            raise ValueError("single-channel sweeps need a sample_interval that is a whole number of mV")
        n1, n2 = n1 * group, n2 * group
        x = _path(ei, first, second, SINGLE_STEP_V, n1, n2, segments)[group - 1::group]
        per_tick = int(round(SINGLE_STEP_V / DAC_LSB_V))
        w = [0] * 40
        mode, n_tick, width = adc_plan(tick, 1)
        n = n_tick * per_tick
        w[15] = mode
        w[16], w[17] = enables(s.channels)[0], per_tick
        w[24], w[25] = n_tick & 0xFFFF, n_tick >> 16
        w[27], w[28] = segments, 1 if up else 0
        w[31], w[32] = 10, -10
        cmd = 0x0D
        prerun.insert(-2, (0x03, [dac_code(ei)]))
    w[0] = dac_code(ei)
    w[1] = s.cal.offset_dac[0]
    w[6] = s.gains[0]
    w[7], w[8], w[9] = reload, pre, mult
    w[11], w[13], w[14] = total, n1, n2
    group = 1 if s.multiplexed else int(round(si / SINGLE_STEP_V))
    plan = Plan(t.name, cmd, w, prerun, standard_postrun(s), s.channels,
                [s.sens[c - 1] for c in s.channels], n, width, 1, total * group, x, "E", _columns, s.cal,
                open_ended=True, point_period=si / v / group, extra={"group": group})
    return plan
