"""What every technique shares: run setup, the plan it produces, stream decoding."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable

from ..calibration import Calibration
from ..encoding import DAC_HALF_V, NCH, dac_code, filter_codes, sens_code

Frame = tuple[int, list[int]]
E_LIMIT = DAC_HALF_V - 1e-4


@dataclass
class RunSetup:
    channels: list[int]          # active channels, ascending, 1-based
    sens: list[float]            # A/V for all 8 channels
    cal: Calibration
    filter: int | None = None    # None = the vendor's automatic choice

    @property
    def gains(self) -> list[int]:
        return [sens_code(s) for s in self.sens]

    @property
    def multiplexed(self) -> bool:
        return len(self.channels) > 1


@dataclass
class Plan:
    technique: str
    block_cmd: int
    block: list[int]
    prerun: list[Frame]
    postrun: list[Frame]
    channels: list[int]
    sens: list[float]            # A/V per active channel
    n: int                       # ADC samples summed per reading
    width: int                   # bytes per reading
    samples: int                 # readings per channel per point
    npts: int
    x: list[float]               # potential or time of each point
    x_name: str                  # "E" or "t"
    columns: Callable[["Plan", list[list[list[int]]]], dict[str, list[float]]]
    cal: Calibration
    open_ended: bool = False     # the instrument streams until sent a stop byte
    quiet: bool = True
    point_period: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def bytes_per_point(self) -> int:
        return self.samples * len(self.channels) * self.width

    @property
    def first_point_timeout(self) -> float:
        return 5.0 + 2 * self.point_period

    @property
    def point_timeout(self) -> float:
        return 2.0 + 2 * self.point_period

    def readings(self, data: bytes, npts: int) -> list[list[list[int]]]:
        """raw[point][sample][channel index] as integers."""
        w, nch = self.width, len(self.channels)
        per = self.bytes_per_point
        out = []
        for p in range(npts):
            base = p * per
            out.append([[int.from_bytes(data[base + (s * nch + j) * w: base + (s * nch + j + 1) * w], "little")
                         for j in range(nch)] for s in range(self.samples)])
        return out

    def decode(self, data: bytes, npts: int | None = None) -> dict[str, list[float]]:
        npts = min(self.npts, len(data) // self.bytes_per_point) if npts is None else npts
        cols = {self.x_name: self.x[:npts]}
        cols.update(self.columns(self, self.readings(data, npts)))
        return cols

    def point(self, data: bytes, k: int) -> dict[str, float]:
        cols = self.columns(self, self.readings(data, 1))
        out = {self.x_name: self.x[k]}
        out.update({name: v[0] for name, v in cols.items()})
        return out

    def amps(self, raw: int, j: int) -> float:
        return self.cal.current(raw, self.n, self.sens[j])


class Technique:
    """Base for technique parameter sets. Subclasses are dataclasses."""

    name = ""
    per_channel_sensitivity = True

    def params(self) -> dict:
        return asdict(self)  # type: ignore[call-overload]

    def unverified(self, channels: list[int]) -> list[str]:
        return []

    def plan(self, setup: RunSetup) -> Plan:
        raise NotImplementedError


def check_potential(name: str, e: float) -> None:
    if not -E_LIMIT <= e <= E_LIMIT:
        raise ValueError(f"{name}={e} V is outside the +/-{E_LIMIT:.4f} V window")


def check_positive(**kw: float) -> None:
    for k, v in kw.items():
        if not v > 0:
            raise ValueError(f"{k} must be positive, got {v}")


def enables(channels: list[int]) -> list[int]:
    """Channel-enable words. Channel 1's slot is shared with an address field the
    vendor software leaves at 0xf0; the instrument treats any non-zero as on,
    which is why every run includes channel 1."""
    if 1 not in channels:
        raise ValueError("channel 1 must be among the active channels")
    w = [0] * NCH
    for c in channels:
        w[c - 1] = 0xF0 if c == 1 else 1
    return w


def standard_prerun(setup: RunSetup, e_start: float, f: int) -> list[Frame]:
    g = setup.gains
    frames: list[Frame] = [
        (0x06, [0] * NCH), (0x06, [0] * NCH),
        (0x03, [dac_code(e_start)]),
        (0x05, list(setup.cal.offset_dac)),
        (0x6B, [255]), (0x0A, [0]), (0x4A, [0]),
        (0x00, g),
        (0x06, filter_codes(f, g)),
        (0x20, []), (0x22, [1]),
    ]
    mask = sum(1 << (c - 1) for c in setup.channels)
    frames += [(0x02, [1, mask])] if setup.multiplexed else [(0x01, []), (0x08, [1]), (0x02, [1, 1])]
    return frames


def standard_postrun(setup: RunSetup) -> list[Frame]:
    return [(0x01, []), (0x09, [0, 0]), (0x03, [32768]), (0x05, list(setup.cal.offset_dac)),
            (0x06, [0] * NCH), (0x08, [1])]
