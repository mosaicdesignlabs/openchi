"""The instrument: link handshake, framed commands, and running a technique."""
from __future__ import annotations

import logging
import struct
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping

from .calibration import CAL_TABLE, CAL_TRIMS, Calibration
from .encoding import NCH, frame, sens_code
from .result import Result
from .techniques.base import Plan, RunSetup, Technique

log = logging.getLogger("openchi")

SYNC, ACK = 0x55, 0xAA
STOP, ABORT = 0x1B, 0x11
MODELS = {"1030D": 0x06}
QUIET_N = 8333                     # samples per quiet-time current reading (~35 ms)
VERIFIED_SENS = {1e-5, 1e-6, 1e-7}       # 1e-3/1e-4 need a gain the vendor measures at connect


class ProtocolError(RuntimeError):
    pass


class UnverifiedWarning(UserWarning):
    """A parameter is outside the range the driver has been checked against."""


@dataclass
class Identity:
    serial: str
    raw: bytes


PointCallback = Callable[[int, dict[str, float]], None]
QuietCallback = Callable[[float, float], None]


def plan_run(technique: Technique, channels: Iterable[int] = (1,),
             sensitivity: float | Mapping[int, float] = 1e-6, filter: int | None = None,
             calibration: Calibration | None = None) -> Plan:
    """Frames, stream layout and decoder for one run. Pure: sends nothing."""
    chans = sorted(set(channels))
    if not chans or chans[0] < 1 or chans[-1] > NCH:
        raise ValueError(f"channels must be within 1..{NCH}")
    if isinstance(sensitivity, Mapping):
        sens = [float(sensitivity.get(c, 1e-6)) for c in range(1, NCH + 1)]
    elif technique.per_channel_sensitivity:
        sens = [float(sensitivity) if c in chans else 1e-6 for c in range(1, NCH + 1)]
    else:
        sens = [float(sensitivity)] + [1e-6] * (NCH - 1)
    for c in chans:
        sens_code(sens[c - 1])
        if technique.per_channel_sensitivity and not any(abs(sens[c - 1] - v) < v * 1e-6 for v in VERIFIED_SENS):
            warnings.warn(f"sensitivity {sens[c - 1]:g} A/V has not been checked against the vendor's "
                          f"conversion", UnverifiedWarning, stacklevel=3)
    for msg in technique.unverified(chans):
        warnings.warn(msg, UnverifiedWarning, stacklevel=3)
    return technique.plan(RunSetup(chans, sens, calibration or Calibration(), filter))


class Potentiostat:
    """A CH Instruments 1000-series multi-channel potentiostat on a serial port.

    >>> with Potentiostat("/dev/ttyUSB0") as pot:
    ...     res = pot.run(SWV(ei=-0.15, ef=-0.45), channels=[1, 2], sensitivity=1e-5)
    ...     res.to_csv("swv.csv")

    ``port`` may also be any object with the ``Transport`` methods, e.g. a
    ``SimulatedInstrument``.
    """

    def __init__(self, port, model: str = "1030D"):
        from .transport import open_serial

        self.model = model
        self.model_byte = MODELS[model]
        self.t = open_serial(port) if isinstance(port, str) else port
        self.calibration: Calibration | None = None
        self._identity: Identity | None = None

    def close(self) -> None:
        self.t.close()

    def __enter__(self) -> "Potentiostat":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- link ---------------------------------------------------------------

    def _handshake(self, tries: int = 3) -> None:
        last = b""
        for _ in range(tries):
            self.t.flush_input()
            self.t.write(bytes([SYNC]))
            if self.t.read(1, 0.25) != bytes([SYNC]):
                continue
            self.t.write(bytes([self.model_byte]))
            last = self.t.read(1, 0.25)
            if last == bytes([ACK]):
                return
            time.sleep(0.05)
        hint = " (wrong model?)" if last == b"\xfe" else ""
        raise ProtocolError(f"handshake failed, last reply {last.hex() or 'none'}{hint}")

    def command(self, cmd: int, words: Iterable[int] = (), reply: int = 0, timeout: float = 1.0) -> bytes:
        """Send one framed command; return its fixed-length reply, if any."""
        self._handshake()
        self.t.write(frame(cmd, list(words)))
        if not reply:
            return b""
        data = self.t.read(reply, timeout)
        if len(data) != reply:
            raise ProtocolError(f"cmd 0x{cmd:02x}: got {len(data)} of {reply} bytes")
        return data

    def _raw(self, b: int) -> None:
        self.t.write(bytes([b]))

    # -- read-only queries ----------------------------------------------------

    def read_eeprom(self, addr: int, length: int) -> bytes:
        """Read instrument EEPROM. There is deliberately no write counterpart."""
        return self.command(0x70, [addr, length], length, 1.0 + length / 1000)

    def identify(self) -> Identity:
        r = self.command(0x3E, [], 26)
        self._identity = Identity(r[: r.index(0)].decode("ascii", "replace") if 0 in r else r.hex(), r)
        return self._identity

    def read_calibration(self) -> Calibration:
        self.read_eeprom(0x00, 4)
        table = self.read_eeprom(*CAL_TABLE)
        self.read_eeprom(0xF0, 1)
        self.read_eeprom(0xF8, 1)
        trims = self.read_eeprom(*CAL_TRIMS)
        self.calibration = Calibration.from_eeprom(table, trims)
        return self.calibration

    def read_current(self, sensitivity: float = 1e-5) -> float:
        """Channel-1 current at the present cell state (the quiet-time monitor)."""
        cal = self.calibration or self.read_calibration()
        raw = struct.unpack("<I", self.command(0x07, [1, QUIET_N], 4, 1.0))[0]
        return cal.current(raw, QUIET_N, sensitivity)

    # -- running --------------------------------------------------------------

    def plan(self, technique: Technique, channels: Iterable[int] = (1,),
             sensitivity: float | Mapping[int, float] = 1e-6, filter: int | None = None) -> Plan:
        """Build the frames for a run without touching the instrument."""
        return plan_run(technique, channels, sensitivity, filter, self.calibration)

    def run(self, technique: Technique, channels: Iterable[int] = (1,),
            sensitivity: float | Mapping[int, float] = 1e-6, quiet_time: float = 2.0,
            filter: int | None = None, on_point: PointCallback | None = None,
            should_stop: Callable[[], bool] | None = None,
            on_quiet: QuietCallback | None = None) -> Result:
        """Run a technique and return its data.

        ``sensitivity`` is the current range in A/V, one value for all channels
        or a mapping per channel. ``on_point(index, values)`` is called as each
        point arrives. ``should_stop()`` is polled between points and between
        quiet-time readings; returning True ends the run early and returns the
        points so far. During the quiet time the cell is held at the starting
        potential and channel 1's current is read about every 35 ms;
        ``on_quiet(t, amps)`` gets each reading, and all of them are kept in
        ``meta["quiet_trace"]`` as ``[t, amps]`` pairs.
        """
        if self.calibration is None:
            self.read_calibration()
        plan = self.plan(technique, channels, sensitivity, filter)
        started = datetime.now(timezone.utc)
        for cmd, words in plan.prerun:
            self.command(cmd, words)
        quiet = self._quiet(quiet_time, plan, on_quiet, should_stop) if plan.quiet else []
        if should_stop and should_stop():
            data = self._stopped_before_stream(plan)
        else:
            data = self._stream(plan, on_point, should_stop)
        res = Result(technique.name, technique.params(), plan.channels,
                     {c: plan.sens[k] for k, c in enumerate(plan.channels)},
                     plan.decode(data, len(data) // plan.bytes_per_point))
        res.meta.update(started=started.isoformat(), model=self.model, n_samples=plan.n,
                        quiet_current=quiet[-1][1] if quiet else None, quiet_trace=quiet,
                        calibration=self.calibration.to_dict())
        if self._identity:
            res.meta["serial"] = self._identity.serial
        return res

    def _quiet(self, qt: float, plan: Plan, on_quiet: QuietCallback | None = None,
               should_stop: Callable[[], bool] | None = None) -> list[list[float]]:
        out = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < qt:
            if should_stop and should_stop():
                break
            raw = struct.unpack("<I", self.command(0x07, [1, QUIET_N], 4, 1.0))[0]
            point = [round(time.monotonic() - t0, 4), self.calibration.current(raw, QUIET_N, plan.sens[0])]
            out.append(point)
            if on_quiet:
                on_quiet(*point)
        return out

    def _stopped_before_stream(self, plan: Plan) -> bytes:
        for cmd, words in plan.postrun:
            self.command(cmd, words)
        return b""

    def _stream(self, plan: Plan, on_point, should_stop) -> bytes:
        per = plan.bytes_per_point
        total = plan.npts * per
        data = bytearray()
        self._handshake()
        self.t.write(frame(plan.block_cmd, plan.block))
        deadline = time.monotonic() + plan.first_point_timeout
        stopped = False
        try:
            while len(data) < total:
                if should_stop and should_stop():
                    stopped = True
                    break
                want = min(total - len(data), per - len(data) % per)
                chunk = self.t.read(want, max(0.0, deadline - time.monotonic()))
                if not chunk:
                    raise ProtocolError(f"{plan.technique} stream stalled at {len(data)} of {total} bytes")
                data += chunk
                deadline = time.monotonic() + plan.point_timeout
                if on_point and len(data) % per == 0:
                    k = len(data) // per - 1
                    on_point(k, plan.point(bytes(data[k * per:]), k))
        except BaseException:
            self._raw(ABORT if not plan.open_ended else STOP)
            raise
        finally:
            if plan.open_ended or stopped:
                self._raw(STOP)
                time.sleep(0.01)
                self._raw(STOP)
            time.sleep(0.05)
            self.t.flush_input()
            for cmd, words in plan.postrun:
                self.command(cmd, words)
        return bytes(data[: len(data) - len(data) % per])
