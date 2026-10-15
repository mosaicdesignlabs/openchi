"""Byte transports: a real serial port, or a simulated instrument for tests."""
from __future__ import annotations

import errno
import os
import struct
import sys
import time
from typing import Callable, Protocol

BAUD = 115200


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...
    def read(self, n: int, timeout: float) -> bytes: ...
    def flush_input(self) -> None: ...
    def close(self) -> None: ...


class PosixSerial:
    """115200 8N1, raw, DTR/RTS held low. Standard library only (Linux, macOS)."""

    def __init__(self, port: str, baud: int = BAUD):
        import fcntl
        import termios

        self._termios = termios
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            speed = getattr(termios, f"B{baud}")
            attrs[4] = attrs[5] = speed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            try:
                fcntl.ioctl(self.fd, termios.TIOCMBIC, struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS))
            except OSError as e:
                # A pty (a simulated instrument) has no modem lines.
                if e.errno != errno.ENOTTY:
                    raise
            termios.tcflush(self.fd, termios.TCIOFLUSH)
        except BaseException:
            os.close(self.fd)
            raise

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self.fd, view)
            view = view[n:]
        self._termios.tcdrain(self.fd)

    def read(self, n: int, timeout: float) -> bytes:
        import select

        buf = bytearray()
        end = time.monotonic() + timeout
        while len(buf) < n:
            left = end - time.monotonic()
            if left <= 0:
                break
            r, _, _ = select.select([self.fd], [], [], left)
            if r:
                buf += os.read(self.fd, n - len(buf))
        return bytes(buf)

    def flush_input(self) -> None:
        self._termios.tcflush(self.fd, self._termios.TCIFLUSH)

    def close(self) -> None:
        os.close(self.fd)


class PySerial:
    """Same port settings through pyserial, for Windows (``pip install openchi[serial]``)."""

    def __init__(self, port: str, baud: int = BAUD):
        import serial

        self.s = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1, timeout=0,
                               rtscts=False, dsrdtr=False)
        self.s.dtr = False
        self.s.rts = False
        self.s.reset_input_buffer()

    def write(self, data: bytes) -> None:
        self.s.write(data)
        self.s.flush()

    def read(self, n: int, timeout: float) -> bytes:
        self.s.timeout = max(timeout, 0)
        return self.s.read(n)

    def flush_input(self) -> None:
        self.s.reset_input_buffer()

    def close(self) -> None:
        self.s.close()


def open_serial(port: str) -> Transport:
    if sys.platform == "win32":
        return PySerial(port)
    return PosixSerial(port)


Handler = Callable[[int, list[int]], bytes]


class SimulatedInstrument:
    """Plays the instrument's side of the link from canned replies.

    It answers the sync/model handshake, parses each frame, records it in
    ``frames``, and queues whatever ``handler(cmd, words)`` returns. A raw stop
    byte (0x1b) or abort (0x11) discards anything still queued, as the hardware
    does with the tail of an open-ended stream.
    """

    def __init__(self, handler: Handler, model: int = 0x06):
        self.handler, self.model = handler, model
        self.frames: list[tuple[int, list[int]]] = []
        self.raw: list[int] = []
        self._out = bytearray()
        self._state = "idle"
        self._buf = bytearray()

    def write(self, data: bytes) -> None:
        for b in data:
            self._byte(b)

    def _byte(self, b: int) -> None:
        if self._state == "idle":
            if b == 0x55:
                self._out.append(0x55)
                self._state = "model"
            else:
                self.raw.append(b)
                if b in (0x1B, 0x11):
                    self._out.clear()
        elif self._state == "model":
            if b == self.model:
                self._out.append(0xAA)
                self._state = "frame"
                self._buf.clear()
            else:
                self._out += b"\xfe\xfe"
                self._state = "idle"
        else:
            self._buf.append(b)
            if len(self._buf) >= 4:
                cmd, n = struct.unpack_from("<HH", self._buf)
                if len(self._buf) == 4 + 2 * n:
                    words = list(struct.unpack_from(f"<{n}H", self._buf, 4))
                    self.frames.append((cmd, words))
                    self._out += self.handler(cmd, words)
                    self._state = "idle"

    def read(self, n: int, timeout: float) -> bytes:
        out = bytes(self._out[:n])
        del self._out[:n]
        return out

    def flush_input(self) -> None:
        if self._state == "idle":
            self._out.clear()

    def close(self) -> None:
        pass
