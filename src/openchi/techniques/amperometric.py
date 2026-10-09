"""Time-based techniques: amperometric i-t, chronoamperometry, open-circuit potential."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..encoding import NCH, PROC_TIME_S, WIDTH, adc_plan, dac_code, f32, offset_dac_code, timer
from .base import (Plan, RunSetup, Technique, check_positive, check_potential, enables, standard_postrun,
                   standard_prerun)

LINE_HZ = 60.0
SAMPLE_S = 2e-6
SI_STEP_S = 1e-5
MULTI_K4_OVERHEAD_S = 2.7e-4
MAX_3BYTE_SUM = 256               # 16-bit samples that fit a 24-bit sum


def _si_filter(si: float) -> int:
    return int(math.log10(f32(si) / 1e-7) + 0.0001)


def interval(si: float) -> float:
    """The sample interval as the vendor holds it: whole 10 us steps times
    float32(1e-5). At 0.5 ms this lands a hair under, one timer tick short."""
    return f32(round(si / SI_STEP_S) * f32(SI_STEP_S))


def _line_window(avail: float) -> float:
    cycle = 1.0 / LINE_HZ
    return math.floor(avail / cycle) * cycle if avail >= cycle else avail


def _fit(window: float) -> int:
    """ADC samples that fit strictly inside ``window``."""
    return max(0, math.ceil(window / SAMPLE_S - 1e-6) - 1)


def summed_n(si: float, nch: int, k: int) -> int:
    """Samples summed per reading: the per-channel slot minus processing time,
    cut to whole mains cycles when at least one fits."""
    if nch == 1:
        overhead = k * PROC_TIME_S
    else:
        overhead = (k - 1) * PROC_TIME_S if k <= 3 else MULTI_K4_OVERHEAD_S
    return _fit(_line_window(si / nch - overhead))


def average_shift(si: float, nch: int = 1) -> int:
    """log2 of the firmware's averaging count for 2-byte averaged readings.
    Channels are sampled in pairs, so three or four channels halve the count."""
    return int(math.log2(si / 4e-6 / math.ceil(nch / 2)))


@dataclass
class Readout:
    mode: int
    n: int                        # samples summed per reading (1 when averaged)
    width: int
    words: tuple[int, int]        # block words 24, 25


def averaged(si: float, nch: int) -> Readout:
    s = average_shift(si, nch)
    return Readout(0x52 if nch > 1 else 2, 1, 2, (1 << s, s))


def summed(si: float, nch: int) -> Readout:
    if nch == 1:
        k, _, width = adc_plan(f32(si), 1)
        n = summed_n(si, 1, k)
        mode = k
    else:
        k, n = 3, summed_n(si, nch, 3)
        if n > MAX_3BYTE_SUM:
            k, n = 4, summed_n(si, nch, 4)
        if n > 0xFFFF:
            raise NotImplementedError(f"{nch}-channel reading of {n} samples needs the 5-byte mode, "
                                      f"which has not been characterised")
        mode, width = 0x50 | k, WIDTH[k]
    return Readout(mode, n, width, (n & 0xFFFF, n >> 16))


def _gap(what: str, lo: float, hi: float) -> NotImplementedError:
    return NotImplementedError(
        f"{what} between {lo * 1e3:g} and {hi * 1e3:g} ms has not been characterised (the vendor switches "
        f"read-out mode somewhere in that range); use an interval of at most {lo * 1e3:g} ms or at least "
        f"{hi * 1e3:g} ms")


def _time_axis(si: float, npts: int) -> list[float]:
    return [round((k + 1) * si, 9) for k in range(npts)]


def _current_columns(plan: Plan, raw):
    return {f"i{c}": [plan.amps(p[0][j], j) for p in raw] for j, c in enumerate(plan.channels)}


def _potential_columns(plan: Plan, raw):
    return {"E1": [plan.cal.potential(p[0][0], plan.n) for p in raw]}


@dataclass
class AmperometricIT(Technique):
    """Amperometric i-t: hold ``e`` and record current every ``sample_interval``
    for ``run_time`` seconds."""

    e: float = 0.0
    sample_interval: float = 0.1
    run_time: float = 400.0

    name = "i-t"

    def __post_init__(self):
        check_potential("e", self.e)
        check_positive(sample_interval=self.sample_interval, run_time=self.run_time)
        if self.npts < 1:
            raise ValueError("run_time must be at least one sample_interval")

    @property
    def npts(self) -> int:
        return int(self.run_time / self.sample_interval + 1e-9)

    def unverified(self, channels):
        if len(channels) > 1 and not 0.0005 <= self.sample_interval <= 0.2:
            return [f"multi-channel i-t at {self.sample_interval * 1e3:g} ms: only 0.5-200 ms has been checked"]
        if len(channels) == 1 and not 0.001 <= self.sample_interval <= 0.1:
            return [f"single-channel i-t at {self.sample_interval * 1e3:g} ms: only 1-100 ms has been checked"]
        return []

    def readout(self, nch: int) -> Readout:
        si = self.sample_interval
        if nch > 1:
            return averaged(si, nch) if 3 * PROC_TIME_S > si / nch else summed(si, nch)
        if si <= 0.01:
            return averaged(si, 1)
        if si >= 0.1:
            return summed(si, 1)
        raise _gap("single-channel i-t", 0.01, 0.1)

    def plan(self, s: RunSetup) -> Plan:
        si = self.sample_interval
        r = self.readout(len(s.channels))
        od = list(s.cal.offset_dac)
        od[0] = offset_dac_code(s.cal.offset_trim[0], bias_v=self.e)
        w = [0] * 40
        w[0] = 32768
        w[1] = od[0]
        w[6] = s.gains[0]
        w[7], w[8], w[9] = timer(interval(si))
        w[11] = self.npts
        w[13] = w[14] = 1
        w[15] = r.mode
        w[16:24] = enables(s.channels)
        w[24], w[25] = r.words
        n, width = r.n, r.width
        w[27] = 1
        w[28] = 1 if self.e != 0 else 0
        w[31], w[32] = 10, -10
        prerun = standard_prerun(s, 0.0, _si_filter(si))
        prerun[3] = (0x05, od)
        post = standard_postrun(s)
        if not s.multiplexed:
            prerun.insert(-2, (0x03, [32768]))
            post.insert(0, (0x01, []))
        return Plan(self.name, 0x1A, w, prerun, post, s.channels,
                    [s.sens[c - 1] for c in s.channels], n, width, 1, self.npts, _time_axis(si, self.npts),
                    "t", _current_columns, s.cal, open_ended=True, point_period=si)


@dataclass
class CA(Technique):
    """Chronoamperometry: from ``ei``, step between ``eh`` and ``el`` for
    ``steps`` steps of ``pulse_width`` seconds each."""

    ei: float
    eh: float
    el: float
    steps: int = 2
    pulse_width: float = 0.25
    sample_interval: float = 0.00025
    initial_direction: str = "positive"

    name = "CA"

    def __post_init__(self):
        for k in ("ei", "eh", "el"):
            check_potential(k, getattr(self, k))
        check_positive(pulse_width=self.pulse_width, sample_interval=self.sample_interval)
        if self.steps < 1:
            raise ValueError("steps must be at least 1")
        if self.initial_direction not in ("positive", "negative"):
            raise ValueError("initial_direction must be 'positive' or 'negative'")

    @property
    def per_step(self) -> int:
        return int(round(self.pulse_width / self.sample_interval))

    def unverified(self, channels):
        lo, hi = (0.0005, 0.1) if len(channels) > 1 else (0.001, 0.01)
        if not lo <= self.sample_interval <= hi:
            return [f"{self.name} at {self.sample_interval * 1e3:g} ms on {len(channels)} channel(s): only "
                    f"{lo * 1e3:g}-{hi * 1e3:g} ms has been checked"]
        return []

    def readout(self, nch: int) -> Readout:
        si = self.sample_interval
        if nch > 1 or si <= 0.001:
            return averaged(si, nch)
        if si >= 0.01:
            return summed(si, 1)
        raise _gap(f"single-channel {self.name}", 0.001, 0.01)

    def plan(self, s: RunSetup) -> Plan:
        si = self.sample_interval
        r = self.readout(len(s.channels))
        up = self.initial_direction == "positive"
        first, second = (self.eh, self.el) if up else (self.el, self.eh)
        npts = self.steps * self.per_step
        w = [0] * 40
        w[0] = dac_code(self.ei)
        w[1] = s.cal.offset_dac[0]
        w[4], w[5] = dac_code(first), dac_code(second)
        w[6] = s.gains[0]
        w[7], w[8], w[9] = timer(interval(si))
        w[11], w[13], w[14] = npts, self.per_step, 1
        w[15] = r.mode
        w[16:24] = enables(s.channels)
        w[24], w[25] = r.words
        w[27], w[28] = self.steps, 1 if up else 0
        w[31], w[32] = 10, -10
        prerun = standard_prerun(s, self.ei, _si_filter(si))
        post = standard_postrun(s)
        if not s.multiplexed:
            prerun.insert(-2, (0x03, [dac_code(self.ei)]))
            post.insert(0, (0x01, []))
        return Plan(self.name, 0x10, w, prerun, post, s.channels,
                    [s.sens[c - 1] for c in s.channels], r.n, r.width, 1, npts, _time_axis(si, npts), "t",
                    _current_columns, s.cal, point_period=si)


@dataclass
class OCP(Technique):
    """Open-circuit potential versus time on channel 1."""

    sample_interval: float = 0.1
    run_time: float = 400.0

    name = "OCP"
    per_channel_sensitivity = False

    def __post_init__(self):
        check_positive(sample_interval=self.sample_interval, run_time=self.run_time)

    @property
    def npts(self) -> int:
        return int(round(self.run_time / self.sample_interval))

    def plan(self, s: RunSetup) -> Plan:
        if s.channels != [1]:
            raise ValueError("OCP is measured on channel 1 only")
        s = RunSetup([1], [1e-6] * NCH, s.cal, s.filter)
        si = self.sample_interval
        mode, _, width = adc_plan(f32(si), 1)
        n = summed_n(si, 1, mode)
        w = [0] * 40
        w[0] = 32768
        w[1] = s.cal.offset_dac[0]
        w[6] = s.gains[0]
        w[7], w[8], w[9] = timer(interval(si))
        w[11] = 1
        w[13] = w[14] = 1
        w[15] = mode
        w[16:24] = [0xF0, 1] + [0] * (NCH - 2)
        w[24], w[25] = n & 0xFFFF, n >> 16
        w[27] = 1
        w[31], w[32] = 10, -10
        prerun = standard_prerun(s, 0.0, _si_filter(si))[:11] + [(0x08, [10]), (0x5B, [1, 0]), (0x5C, [1, 1])]
        post = [(0x5C, [1, 0]), (0x08, [1])] + standard_postrun(s)
        return Plan(self.name, 0x1D, w, prerun, post, [1], [s.sens[0]], n, width, 1, self.npts,
                    _time_axis(si, self.npts), "t", _potential_columns, s.cal, open_ended=True, quiet=False,
                    point_period=si)


def _charge_columns(plan: Plan, raw):
    si = plan.extra["si"]
    cols = {}
    for j, c in enumerate(plan.channels):
        i = [plan.amps(p[0][j], j) for p in raw]
        q, acc = [], 0.0
        for v in i:
            acc += v * si
            q.append(acc)
        cols[f"q{c}"] = q
        cols[f"i{c}"] = i
    return cols


@dataclass
class CC(Technique):
    """Chronocoulometry: step from ``ei`` to ``ef`` and back for ``steps``
    steps of ``pulse_width`` seconds. Reports current and its running integral."""

    ei: float
    ef: float
    steps: int = 2
    pulse_width: float = 0.25
    sample_interval: float = 0.00025

    name = "CC"

    def __post_init__(self):
        check_potential("ei", self.ei)
        check_potential("ef", self.ef)
        check_positive(pulse_width=self.pulse_width, sample_interval=self.sample_interval)
        if self.steps < 1:
            raise ValueError("steps must be at least 1")

    def unverified(self, channels):
        return [] if self.ef >= self.ei else ["CC with ef below ei has not been checked"]

    def plan(self, s: RunSetup) -> Plan:
        up = self.ef >= self.ei
        ca = CA(self.ei, max(self.ei, self.ef), min(self.ei, self.ef), self.steps, self.pulse_width,
                self.sample_interval, "positive" if up else "negative")
        p = ca.plan(s)
        p.technique = self.name
        p.block[4], p.block[5] = dac_code(self.ef), dac_code(self.ei)
        p.columns = _charge_columns
        p.extra["si"] = self.sample_interval
        return p
