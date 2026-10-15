"""Link faults: late echoes, lost replies, cleanup after a failed run, and the trace."""
from __future__ import annotations

import time

import pytest

from openchi import ProtocolError
from openchi import instrument as inst
from test_quiet import _sim, _swv


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(inst, "HANDSHAKE_SETTLE_S", 0)
    monkeypatch.setattr(inst, "CLEANUP_SETTLE_S", 0)
    monkeypatch.setattr(inst, "REPLY_TIMEOUT_S", 0.01)


class Faulty:
    """Wraps a simulated instrument; ``faults`` scripts what goes wrong, in order.

    - ``"late"``: hold back the echo of the next sync until after the next read.
    - ``"later"``: hold it back until the next write, i.e. past the next flush.

    A sync received while the instrument waits for the model byte is treated
    as a fresh sync (echoed again), which is what the stray 55 replies suggest.
    - ``"drop_reply"``: swallow the next command reply.
    - ``"mute"``: answer nothing at all from now on.
    """

    def __init__(self, sim, faults=()):
        self.sim, self.faults = sim, list(faults)
        self._held = b""
        self._release_on_write = False
        self.mute = False

    def write(self, data: bytes) -> None:
        if self._held and self._release_on_write:
            self.sim._out += self._held
            self._held = b""
        for b in data:
            if self.mute:
                continue
            if self.sim._state == "model" and b == 0x55:
                self.sim._out.append(0x55)
                continue
            before = len(self.sim._out)
            self.sim._byte(b)
            if b == 0x55 and self.faults and self.faults[0] in ("late", "later") and len(self.sim._out) > before:
                self._release_on_write = self.faults.pop(0) == "later"
                self._held += bytes(self.sim._out[before:])
                del self.sim._out[before:]
            elif self.faults and self.faults[0] == "drop_reply" and self.sim._state == "idle" and \
                    len(self.sim._out) > before:
                self.faults.pop(0)
                del self.sim._out[before:]
            if self.faults and self.faults[0] == "mute" and self.sim._state == "idle" and self.sim.frames:
                self.faults.pop(0)
                self.mute = True

    def read(self, n: int, timeout: float) -> bytes:
        if self.mute:
            return b""
        out = self.sim.read(n, timeout)
        if self._held and not self._release_on_write:
            self.sim._out[:0] = self._held
            self._held = b""
        return out

    def flush_input(self) -> None:
        self.sim.flush_input()

    def close(self) -> None:
        pass


def test_late_echo_does_not_desynchronise_the_handshake():
    _, sim = _sim()
    pot = inst.Potentiostat(Faulty(sim, ["late"]))
    assert len(pot.read_eeprom(0, 4)) == 4
    assert pot.stats["retries"] >= 1
    assert any("late-echo" in line or "stray" in line for line in pot.trace())
    assert len(pot.read_eeprom(0, 4)) == 4


def test_echo_arriving_after_the_flush_is_recognised_by_the_trailing_ack():
    _, sim = _sim()
    pot = inst.Potentiostat(Faulty(sim, ["later"]))
    assert len(pot.read_eeprom(0, 4)) == 4
    assert any("late-echo" in line for line in pot.trace())
    assert len(pot.read_eeprom(0, 4)) == 4


def test_missing_reply_raises_with_the_bytes_and_a_trace():
    _, sim = _sim()
    pot = inst.Potentiostat(Faulty(sim, ["drop_reply"]))
    with pytest.raises(ProtocolError, match=r"cmd 0x70: got 0 of 4 bytes \(none\)") as e:
        pot.read_eeprom(0, 4)
    assert e.value.trace and e.value.trace[-1].split()[1] == "error"
    assert pot.stats["failures"] == 1


def test_a_failure_in_the_quiet_time_still_turns_the_cell_off():
    fx, sim = _sim()
    pot = inst.Potentiostat(sim)
    pot.read_calibration()
    t0 = time.monotonic()
    calls = {"n": 0}
    real = pot.command

    def flaky(cmd, words=(), reply=0, timeout=1.0):
        if cmd == 0x07:
            calls["n"] += 1
            if calls["n"] == 3:
                raise pot._error("handshake failed, last reply none")
        return real(cmd, words, reply, timeout)

    pot.command = flaky
    with pytest.raises(ProtocolError):
        pot.run(_swv(fx), channels=fx["macro"]["chans"], sensitivity=1e-5, quiet_time=5)
    assert time.monotonic() - t0 < 2
    sent = [c for c, _ in sim.frames]
    assert 0x16 not in sent
    assert sent[-6:] == [c for c, _ in pot.plan(_swv(fx), fx["macro"]["chans"], 1e-5).postrun][-6:]
    assert any(line.split()[1:3] == ["cleanup", "ok"] for line in pot.trace())


def test_cleanup_failure_does_not_mask_the_original_error():
    fx, sim = _sim()
    faulty = Faulty(sim)
    pot = inst.Potentiostat(faulty)
    pot.read_calibration()
    real = pot.command

    def mute_on_quiet(cmd, words=(), reply=0, timeout=1.0):
        if cmd == 0x07:
            faulty.mute = True
        return real(cmd, words, reply, timeout)

    pot.command = mute_on_quiet
    with pytest.raises(ProtocolError, match="handshake failed"):
        pot.run(_swv(fx), channels=fx["macro"]["chans"], sensitivity=1e-5, quiet_time=5)
    assert any(line.split()[1:3] == ["cleanup", "failed"] for line in pot.trace())


def test_quiet_interval_spaces_the_readings():
    fx, sim = _sim()
    with inst.Potentiostat(sim) as pot:
        res = pot.run(_swv(fx), channels=fx["macro"]["chans"], sensitivity=1e-5, quiet_time=0.5,
                      quiet_interval=0.2)
    times = [t for t, _ in res.meta["quiet_trace"]]
    assert len(times) == 3
    assert all(b - a >= 0.19 for a, b in zip(times, times[1:]))
    assert len(res) > 0
