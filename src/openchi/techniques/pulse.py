"""Differential and normal pulse voltammetry (one block format, two modes)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..encoding import adc_plan, dac_code, f32, step16, timer
from .base import (Plan, RunSetup, Technique, check_positive, check_potential, enables, standard_postrun,
                   standard_prerun)

DPV_W1 = 32760


def _auto_filter(pulse_width: float) -> int:
    return int(math.log10(f32(pulse_width) / 3.000000106112566e-07) + 0.0001)


def _dpv_columns(plan: Plan, raw):
    b, q = (1, 0) if len(plan.channels) == 1 else (0, 1)
    cols = {}
    for j, c in enumerate(plan.channels):
        base = [plan.amps(p[b][j], j) for p in raw]
        pulse = [plan.amps(p[q][j], j) for p in raw]
        cols[f"i{c}_diff"] = [b - a for a, b in zip(base, pulse)]
        cols[f"i{c}_base"] = base
        cols[f"i{c}_pulse"] = pulse
    return cols


def _npv_columns(plan: Plan, raw):
    return {f"i{c}": [plan.amps(p[0][j], j) for p in raw] for j, c in enumerate(plan.channels)}


@dataclass
class _Pulse(Technique):
    ei: float
    ef: float
    incre: float = 0.004
    pulse_width: float = 0.05
    sample_width: float = 0.0167
    pulse_period: float = 0.5

    def _check(self, amp: float) -> None:
        check_potential("ei", self.ei)
        check_potential("ef", self.ef)
        check_positive(incre=self.incre, pulse_width=self.pulse_width, sample_width=self.sample_width,
                       pulse_period=self.pulse_period)
        if self.sample_width > self.pulse_width:
            raise ValueError("sample_width must not exceed pulse_width")
        if self.pulse_width >= self.pulse_period:
            raise ValueError("pulse_width must be shorter than pulse_period")
        if self.npts < 1:
            raise ValueError("|ef - ei| must be at least one increment")
        for e in (self.ei, self.ef):
            check_potential("ei/ef + amplitude", e + amp)
            check_potential("ei/ef - amplitude", e - amp)

    @property
    def npts(self) -> int:
        return int(round(abs(self.ef - self.ei) / self.incre))

    def _plan(self, s: RunSetup, w0: int, step_a: tuple, step_b: tuple, npv: bool, columns, samples) -> Plan:
        up = self.ef >= self.ei
        inc = self.incre if up else -self.incre
        mode, n, width = adc_plan(f32(self.sample_width), len(s.channels))
        f = _auto_filter(self.pulse_width) if s.filter is None else s.filter
        w = [0] * 43
        w[0] = w0
        w[1] = DPV_W1
        w[2], w[3] = step_a
        w[4], w[5] = step_b
        w[6] = s.gains[0]
        w[7], w[8], w[9] = timer(self.pulse_period - self.pulse_width)
        w[11], w[12], w[13] = timer(self.pulse_width)
        w[15] = self.npts
        w[16] = w[17] = 1
        w[18] = mode
        w[19:27] = enables(s.channels)
        w[27], w[28] = n & 0xFFFF, n >> 16
        w[30] = 1
        w[31] = 1 if up else 0
        w[34] = 1 if npv else 0
        w[35] = -10
        prerun = standard_prerun(s, self.ei, f)
        if not s.multiplexed:
            prerun.insert(-2, (0x03, [dac_code(self.ei)]))
        x = [round(self.ei + (k + 1) * inc, 6) for k in range(self.npts)]
        return Plan(self.name, 0x13, w, prerun, standard_postrun(s), s.channels,
                    [s.sens[c - 1] for c in s.channels], n, width, samples, self.npts, x, "E", columns, s.cal,
                    point_period=self.pulse_period)


@dataclass
class DPV(_Pulse):
    """Differential pulse voltammetry. Each point gives the base current, the
    pulse current and their difference (pulse - base) for every channel.

    Multiplexed runs stream (base, pulse) per point; single-channel runs
    stream (pulse, base)."""

    amplitude: float = 0.05

    name = "DPV"

    def __post_init__(self):
        self._check(self.amplitude)

    def plan(self, s: RunSetup) -> Plan:
        up = self.ef >= self.ei
        a = self.amplitude if up else -self.amplitude
        inc = self.incre if up else -self.incre
        return self._plan(s, dac_code(self.ei + inc), step16(f32(f32(a) - f32(inc))), step16(-a), False,
                          _dpv_columns, 2)


@dataclass
class NPV(_Pulse):
    """Normal pulse voltammetry: pulses from ``ei`` to ei + k * incre, current
    sampled at the end of each pulse."""

    name = "NPV"

    def __post_init__(self):
        self._check(0.0)

    def plan(self, s: RunSetup) -> Plan:
        up = self.ef >= self.ei
        inc = self.incre if up else -self.incre
        st = step16(-inc)
        return self._plan(s, dac_code(self.ei), st, st, True, _npv_columns, 1)
