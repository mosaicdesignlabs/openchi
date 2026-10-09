"""Instrument calibration, read from the instrument's own EEPROM (read-only)."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .encoding import ADC_FS_V, NCH, offset_dac_code

CAL_N = 50000      # samples behind each factory-calibration ADC reading
CAL_TABLE = (0x00, 168)
CAL_TRIMS = (0xF0, 16)


def adc_volts(raw: float, n: int) -> float:
    """Uncalibrated ADC volts for a sum of ``n`` 16-bit offset-binary samples."""
    return (raw / n - 32768.0) * ADC_FS_V / 32768.0


@dataclass
class Calibration:
    """ADC offset and gain plus the per-channel offset-DAC codes.

    ``Calibration()`` is the uncalibrated identity, which is what the vendor
    software also falls back to when the EEPROM is blank.
    """

    adc_offset_v: float = 0.0
    gain: float = 1.0
    offset_dac: list[int] = field(default_factory=lambda: [32768] * NCH)
    offset_trim: list[int] = field(default_factory=lambda: [0] * NCH)
    gain_trim: list[float] = field(default_factory=lambda: [1.0] * NCH)

    @classmethod
    def from_eeprom(cls, table: bytes, trims: bytes) -> "Calibration":
        if len(table) != CAL_TABLE[1] or len(trims) != CAL_TRIMS[1]:
            raise ValueError("calibration blocks have the wrong length")
        t = struct.unpack("<42I", table)
        s = [b - 256 if b > 128 else b for b in trims]
        if all(b == 0xFF for b in trims[:1] + trims[8:9]):
            s = [0] * 16
        if t[0] == 0xFFFFFFFF:
            return cls(offset_dac=[offset_dac_code(x) for x in s[:8]], offset_trim=s[:8])
        off = adc_volts(t[0], CAL_N)
        gain = abs((adc_volts(t[1], CAL_N) - off) / 8.0)
        return cls(off, gain, [offset_dac_code(x) for x in s[:8]], s[:8], [1 + x / 50000 for x in s[8:]])

    def volts(self, raw: float, n: int) -> float:
        """Calibrated ADC input voltage for a summed reading."""
        return (adc_volts(raw, n) - self.adc_offset_v) / self.gain

    def current(self, raw: float, n: int, sens: float) -> float:
        """Amps, in the vendor's default "cathodic positive" sign convention."""
        return -self.volts(raw, n) * sens

    def potential(self, raw: float, n: int) -> float:
        """Volts, for open-circuit-potential readings."""
        return -self.volts(raw, n)

    def to_dict(self) -> dict:
        return {"adc_offset_v": self.adc_offset_v, "gain": self.gain, "offset_dac": list(self.offset_dac),
                "offset_trim": list(self.offset_trim), "gain_trim": list(self.gain_trim)}
