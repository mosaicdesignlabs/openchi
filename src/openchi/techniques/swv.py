"""Square-wave voltammetry."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..encoding import adc_plan, dac_code, f32, step16, timer
from .base import Plan, RunSetup, Technique, check_positive, check_potential, enables, standard_postrun, standard_prerun


def _auto_filter(freq: float) -> int:
    return int(math.log10(f32(f32(0.25 / f32(freq)) / 3.000000106112566e-07)) + 0.0001)


def _columns(plan: Plan, raw):
    cols = {}
    for j, c in enumerate(plan.channels):
        fwd = [plan.amps(p[0][j], j) for p in raw]
        rev = [plan.amps(p[1][j], j) for p in raw]
        cols[f"i{c}_diff"] = [a - b for a, b in zip(fwd, rev)]
        cols[f"i{c}_fwd"] = fwd
        cols[f"i{c}_rev"] = rev
    return cols


@dataclass
class SWV(Technique):
    """Square-wave voltammetry from ``ei`` to ``ef``.

    incre: staircase step (V); amp: square-wave amplitude (V, half peak-to-peak);
    freq: square-wave frequency (Hz). Each point gives forward, reverse and
    their difference (forward - reverse) for every channel.
    """

    ei: float
    ef: float
    incre: float = 0.004
    amp: float = 0.025
    freq: float = 15.0

    name = "SWV"

    def __post_init__(self):
        check_potential("ei", self.ei)
        check_potential("ef", self.ef)
        check_positive(incre=self.incre, amp=self.amp, freq=self.freq)
        for e in (self.ei, self.ef):
            check_potential("ei/ef +/- amp", e + self.amp)
            check_potential("ei/ef +/- amp", e - self.amp)
        if self.npts < 1:
            raise ValueError("|ef - ei| must be at least one increment")

    @property
    def npts(self) -> int:
        return int(f32(abs(f32(self.ef) - f32(self.ei)) / f32(self.incre)) + 0.001)

    def unverified(self, channels):
        out = []
        if not 10 <= self.freq <= 400:
            out.append(f"SWV at {self.freq} Hz: only 10-400 Hz has been checked")
        return out

    def plan(self, s: RunSetup) -> Plan:
        up = self.ef >= self.ei
        a = self.amp if up else -self.amp
        inc = self.incre if up else -self.incre
        mode, n, width = adc_plan(f32(f32(1.0 / f32(self.freq)) / 4.0), len(s.channels))
        reload, pre, mult = timer(f32(1.0 / f32(self.freq)) / 2.0)
        f = _auto_filter(self.freq) if s.filter is None else s.filter
        w = [0] * 40
        w[0] = dac_code(self.ei - a + inc)
        w[1] = s.cal.offset_dac[0]
        w[2], w[3] = step16(f32(f32(2 * f32(a)) - f32(inc)))
        w[4], w[5] = step16(-2 * a)
        w[6] = s.gains[0]
        w[7], w[8], w[9] = reload, pre, mult
        w[11] = self.npts
        w[13] = w[14] = 1
        w[15] = mode
        w[16:24] = enables(s.channels)
        w[24], w[25] = n & 0xFFFF, n >> 16
        w[27] = 1
        w[28] = 1 if up else 0
        w[31], w[32] = 10, -10
        return Plan(self.name, 0x16, w, standard_prerun(s, self.ei, f), standard_postrun(s),
                    s.channels, [s.sens[c - 1] for c in s.channels], n, width, 2, self.npts,
                    [round(self.ei + (k + 1) * inc, 6) for k in range(self.npts)], "E", _columns, s.cal,
                    point_period=1.0 / self.freq)
