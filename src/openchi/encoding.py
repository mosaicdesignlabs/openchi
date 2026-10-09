"""Parameter encoders for the instrument's technique blocks.

The vendor software computes these in x87 arithmetic and stores intermediates
as IEEE single precision. Reproducing its words exactly (which the capture
tests demand) needs the same float32 roundings, hence ``f32`` everywhere.
"""
from __future__ import annotations

import math
import struct

DAC_HALF_V = 3.2767999172210693   # float32(3.2768): DAC full scale is +/- this
DAC_LSB_V = 1e-4
ADC_FS_V = 10.0
CLOCK_HZ = 1e8
TICK_MULTI_S = 1e-5               # per channel-sample when channels are multiplexed
TICK_SINGLE_S = 2e-6              # single-channel ADC sample period
PROC_TIME_S = 8.67e-5             # per-reading processing budget per byte of width
NCH = 8

SENS_CODE = {1e-3: 0, 1e-4: 1, 1e-5: 2, 1e-6: 3, 1e-7: 4, 1e-8: 5, 1e-9: 6}
WIDTH = {1: 4, 2: 2, 3: 3, 4: 4, 5: 5}


def f32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", x))[0]


def u16(x: int) -> int:
    return x & 0xFFFF


def frame(cmd: int, words: list[int]) -> bytes:
    """``LE16 cmd | LE16 n | n x LE16`` -- negative words go out two's-complement."""
    return struct.pack("<HH", cmd, len(words)) + b"".join(struct.pack("<H", u16(w)) for w in words)


def sens_code(sens: float) -> int:
    for s, c in SENS_CODE.items():
        if math.isclose(sens, s, rel_tol=1e-6):
            return c
    raise ValueError(f"sensitivity {sens!r} A/V is not one of {sorted(SENS_CODE)}")


def dac_code(e_v: float) -> int:
    """Cell potential -> 16-bit DAC code (0.1 mV/LSB, inverted, 0 V = 32768)."""
    return int((-f32(e_v) / DAC_HALF_V) * 32768.0 + 32768.0 + 0.009999999776482582)


def step16(de_v: float, lsb_v: float = DAC_LSB_V) -> tuple[int, int]:
    """Potential delta -> 16.16 fixed-point DAC-code delta, as (lo, hi) words."""
    y = f32(de_v) / f32(lsb_v) * 65536.0
    v = (int(y + 4294967296.0) if y < 0 else int(y)) & 0xFFFFFFFF
    return v & 0xFFFF, v >> 16


def timer(t_s: float) -> tuple[int, int, int]:
    """Period -> (reload, prescale, mult) for the 100 MHz 16-bit up-counter."""
    n = f32(f32(t_s) * CLOCK_HZ + 0.0010000000474974513)
    if n < 65536.0:
        return 0x10000 - int(n), 0, 0
    if n < 786432.0:
        return 0x10000 - int(n / 12.0), 1, 0
    m = int(n / 65536.0) + 1
    if m < 0x10000:
        return 0x10000 - int(n) // m, 2, m
    n = f32(n / 12.0)
    m = int(n / 65536.0) + 1
    return 0x10000 - int(n) // m, 3, m


def adc_plan(window_s: float, n_active: int) -> tuple[int, int, int]:
    """Sample window per reading -> (mode word, N samples summed, bytes per reading)."""
    single = n_active == 1
    n = f32(window_s / (TICK_SINGLE_S if single else TICK_MULTI_S * n_active))
    per = window_s if single else window_s / n_active
    ni = int(n)
    k = 2 if ni < 2 else 3 if ni < 0x101 else 4 if ni < 0x10001 else 5
    if k * PROC_TIME_S > per:
        k, n = 1, min(n, 65536.0)
    elif n < 2.0:
        k = 2
    elif n < 256.0:
        k = 3
    elif n < 65536.0:
        k = 4
    else:
        k, n = 5, min(n, 16711425.0)
    return (k if single else 0x50 | k), int(n), WIDTH[k]


def filter_codes(f: int, gains: list[int]) -> list[int]:
    """Per-channel low-pass code: F + 2 - range code, clamped to 0..6."""
    return [min(6, max(0, f + 2 - g)) for g in gains]


def offset_dac_code(trim: int, bias_v: float = 0.0, gain: float = 1.0) -> int:
    """EEPROM offset trim (signed ADC LSBs) -> per-channel offset DAC code (cmd 0x05)."""
    return int((-bias_v / gain + f32(trim * 0.00030517578125)) * 3276.699951171875 + 32768.0)
