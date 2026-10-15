"""The instrument: link handshake, framed commands, and running a technique."""
from __future__ import annotations

import logging
import struct
import time
import warnings
from collections import deque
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
HANDSHAKE_TRIES = 4
REPLY_TIMEOUT_S = 0.25
# After a missed echo or ACK, a late reply can still be in flight. Resending
# the sync straight away lets that late echo be taken for the new one, and the
# model byte then lands while the instrument expects a sync (a reply of 55).
HANDSHAKE_SETTLE_S = 0.15
CLEANUP_SETTLE_S = 0.5
SLOW_GAP_S = 0.010                 # echo-to-model-byte gaps above this are counted
TRACE_LEN = 64


class ProtocolError(RuntimeError):
    """A reply was missing or wrong. ``trace`` holds the recent link traffic."""

    def __init__(self, message: str, trace: list[str] | None = None):
        super().__init__(message)
        self.trace = trace or []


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
        self._trace: deque[tuple] = deque(maxlen=TRACE_LEN)
        self._t0 = time.monotonic()
        self.stats = {"handshakes": 0, "retries": 0, "failures": 0, "slow_gaps": 0,
                      "max_gap_ms": 0.0, "max_echo_ms": 0.0, "max_ack_ms": 0.0}

    def close(self) -> None:
        self.t.close()

    # -- diagnostics ----------------------------------------------------------

    def _note(self, *event) -> None:
        self._trace.append((round(time.monotonic() - self._t0, 4), *event))

    def trace(self) -> list[str]:
        """Recent link traffic, oldest first, one line per event."""
        return [" ".join(str(x) for x in ev) for ev in self._trace]

    def _error(self, message: str) -> ProtocolError:
        self.stats["failures"] += 1
        self._note("error", message)
        return ProtocolError(message, self.trace())

    def __enter__(self) -> "Potentiostat":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- link ---------------------------------------------------------------

    def _handshake(self, tries: int = HANDSHAKE_TRIES) -> None:
        """Sync, echo, model byte, ACK. Timings and stray bytes go to the trace."""
        last = b""
        st = self.stats
        for attempt in range(tries):
            if attempt:
                st["retries"] += 1
                time.sleep(HANDSHAKE_SETTLE_S)
                stray = self.t.read(64, 0.01)
                if stray:
                    self._note("stray", stray.hex())
            self.t.flush_input()
            t0 = time.monotonic()
            self.t.write(bytes([SYNC]))
            echo = self.t.read(1, REPLY_TIMEOUT_S)
            t1 = time.monotonic()
            if echo != bytes([SYNC]):
                self._note("hs", attempt, "echo", echo.hex() or "none", f"{(t1 - t0) * 1e3:.1f}ms")
                continue
            self.t.write(bytes([self.model_byte]))
            t2 = time.monotonic()
            last = self.t.read(1, REPLY_TIMEOUT_S)
            if last == bytes([SYNC]):
                # The echo we took was a late one from the previous sync; this
                # is the echo of the latest, and the ACK for our model byte follows.
                if self.t.read(1, REPLY_TIMEOUT_S) == bytes([ACK]):
                    self._note("hs", attempt, "late-echo", "55 aa")
                    last = bytes([ACK])
            t3 = time.monotonic()
            st["handshakes"] += 1
            gap, echo_ms, ack_ms = (t2 - t1) * 1e3, (t1 - t0) * 1e3, (t3 - t2) * 1e3
            st["max_gap_ms"] = max(st["max_gap_ms"], round(gap, 2))
            st["max_echo_ms"] = max(st["max_echo_ms"], round(echo_ms, 2))
            st["max_ack_ms"] = max(st["max_ack_ms"], round(ack_ms, 2))
            if gap > SLOW_GAP_S * 1e3:
                st["slow_gaps"] += 1
            if last == bytes([ACK]):
                if attempt or gap > SLOW_GAP_S * 1e3:
                    self._note("hs", attempt, "ok", f"echo={echo_ms:.1f}ms", f"gap={gap:.1f}ms", f"ack={ack_ms:.1f}ms")
                return
            self._note("hs", attempt, "model", last.hex() or "none",
                       f"echo={echo_ms:.1f}ms", f"gap={gap:.1f}ms", f"ack={ack_ms:.1f}ms")
        hint = " (wrong model?)" if last == b"\xfe" else ""
        raise self._error(f"handshake failed, last reply {last.hex() or 'none'}{hint}")

    def command(self, cmd: int, words: Iterable[int] = (), reply: int = 0, timeout: float = 1.0) -> bytes:
        """Send one framed command; return its fixed-length reply, if any."""
        self._handshake()
        words = list(words)
        self.t.write(frame(cmd, words))
        if cmd != 0x07:
            self._note("cmd", f"0x{cmd:02x}", len(words))
        if not reply:
            return b""
        data = self.t.read(reply, timeout)
        if len(data) != reply:
            raise self._error(f"cmd 0x{cmd:02x}: got {len(data)} of {reply} bytes ({data.hex() or 'none'})")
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
            on_quiet: QuietCallback | None = None, quiet_interval: float = 0.0) -> Result:
        """Run a technique and return its data.

        ``sensitivity`` is the current range in A/V, one value for all channels
        or a mapping per channel. ``on_point(index, values)`` is called as each
        point arrives. ``should_stop()`` is polled between points and between
        quiet-time readings; returning True ends the run early and returns the
        points so far. During the quiet time the cell is held at the starting
        potential and channel 1's current is read back to back (about every
        35 ms, as the vendor software does), or every ``quiet_interval``
        seconds if that is longer. ``on_quiet(t, amps)`` gets each reading,
        and all of them are kept in ``meta["quiet_trace"]`` as ``[t, amps]``
        pairs.

        If the link fails before the scan starts, the post-run frames (cell
        off) are still attempted before the error is raised.
        """
        if self.calibration is None:
            self.read_calibration()
        plan = self.plan(technique, channels, sensitivity, filter)
        started = datetime.now(timezone.utc)
        self._note("run", technique.name, "ch", ",".join(map(str, plan.channels)), f"quiet={quiet_time:g}s")
        try:
            for cmd, words in plan.prerun:
                self.command(cmd, words)
            quiet = (self._quiet(quiet_time, plan, on_quiet, should_stop, quiet_interval)
                     if plan.quiet else [])
        except BaseException:
            self._postrun_after_error(plan)
            raise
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
               should_stop: Callable[[], bool] | None = None, interval: float = 0.0) -> list[list[float]]:
        out = []
        t0 = time.monotonic()
        try:
            while time.monotonic() - t0 < qt:
                if should_stop and should_stop():
                    break
                t_read = time.monotonic()
                raw = struct.unpack("<I", self.command(0x07, [1, QUIET_N], 4, 1.0))[0]
                point = [round(time.monotonic() - t0, 4), self.calibration.current(raw, QUIET_N, plan.sens[0])]
                out.append(point)
                if on_quiet:
                    on_quiet(*point)
                due = min(t_read + interval, t0 + qt)
                while time.monotonic() < due and not (should_stop and should_stop()):
                    time.sleep(min(0.05, max(0.0, due - time.monotonic())))
        finally:
            self._note("quiet", len(out), "readings", f"{time.monotonic() - t0:.2f}s")
        return out

    def _stopped_before_stream(self, plan: Plan) -> bytes:
        for cmd, words in plan.postrun:
            self.command(cmd, words)
        return b""

    def _postrun_after_error(self, plan: Plan) -> None:
        """Best effort to leave the cell off after a failure; never raises."""
        time.sleep(CLEANUP_SETTLE_S)
        try:
            self.t.flush_input()
            for cmd, words in plan.postrun:
                self.command(cmd, words)
            self._note("cleanup", "ok")
        except Exception as e:
            self._note("cleanup", "failed", e)
            log.warning("post-run frames after a failed run did not go through: %s", e)

    def _stream(self, plan: Plan, on_point, should_stop) -> bytes:
        per = plan.bytes_per_point
        total = plan.npts * per
        data = bytearray()
        try:
            self._handshake()
        except BaseException:
            self._postrun_after_error(plan)
            raise
        self.t.write(frame(plan.block_cmd, plan.block))
        deadline = time.monotonic() + plan.first_point_timeout
        stopped = failed = False
        try:
            while len(data) < total:
                if should_stop and should_stop():
                    stopped = True
                    break
                want = min(total - len(data), per - len(data) % per)
                chunk = self.t.read(want, max(0.0, deadline - time.monotonic()))
                if not chunk:
                    head = bytes(data[:16]).hex() or "none"
                    raise self._error(f"{plan.technique} stream stalled at {len(data)} of {total} bytes "
                                      f"(first bytes {head})")
                data += chunk
                deadline = time.monotonic() + plan.point_timeout
                if on_point and len(data) % per == 0:
                    k = len(data) // per - 1
                    on_point(k, plan.point(bytes(data[k * per:]), k))
        except BaseException:
            failed = True
            self._raw(ABORT if not plan.open_ended else STOP)
            raise
        finally:
            self._note("stream", f"{len(data)}/{total}B", "stopped" if stopped else "failed" if failed else "done")
            if plan.open_ended or stopped:
                self._raw(STOP)
                time.sleep(0.01)
                self._raw(STOP)
            time.sleep(0.05)
            self.t.flush_input()
            if failed:
                self._postrun_after_error(plan)
            else:
                for cmd, words in plan.postrun:
                    self.command(cmd, words)
        return bytes(data[: len(data) - len(data) % per])
