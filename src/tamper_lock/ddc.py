"""Serialized DDC helper and its wake-obligation marker."""

import ctypes
import fcntl
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from functools import reduce
from operator import xor
from pathlib import Path

from . import hardware

__all__ = [
    "WAKE_AND_LOCK",
    "WAKE_SECONDS",
    "complete_wake",
    "launch_ddc",
    "note_session_locked",
    "stop_child",
    "wake_obligation",
]

# Serializes DDC transfers. Its size says what a dark external display is owed; zero is nothing.
_DDC_LOCK = Path.home() / ".tamper-lock-ddc.lock"
WAKE_AND_LOCK, _WAKE = 1, 2
WAKE_SECONDS = 20


@contextmanager
def _open_marker(flags: int) -> Generator[int]:
    fd = os.open(_DDC_LOCK, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        yield fd
    finally:
        os.close(fd)


def _marker_state(fd: int) -> int:
    info = os.fstat(fd)
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= _WAKE:
        # The legacy marker stores its state via ftruncate(), so it contains only zero bytes.
        data = os.pread(fd, _WAKE + 1, 0)
        if len(data) <= _WAKE and not any(data):
            return len(data)
    raise OSError(f"Not a valid Dell wake marker: {_DDC_LOCK}")


def wake_obligation() -> int:
    try:
        with _open_marker(os.O_RDONLY) as fd:
            return _marker_state(fd)
    except FileNotFoundError:
        return 0


def note_session_locked() -> None:
    with _open_marker(os.O_RDWR) as fd:
        if _marker_state(fd) == WAKE_AND_LOCK:
            os.ftruncate(fd, _WAKE)


def _require_owner() -> None:
    # A killed guard cannot reap its child. An orphan must stop, even on the same console.
    if os.getppid() == 1 or not hardware.is_console_user():
        raise RuntimeError("guard exited or console user changed during DDC transfer")


def _ddc_panel(op: str, entry: int) -> bool:
    # Based on the MIT-licensed Dell DDC probe.
    ptr, uint, status = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    iokit = ctypes.CDLL(hardware.IOKIT)
    match = hardware.bind(iokit, "IORegistryEntryIDMatching", ptr, ctypes.c_uint64)(entry)
    service = (
        hardware.bind(iokit, "IOServiceGetMatchingService", uint, uint, ptr)(0, match)
        if match
        else 0
    )
    av = (
        hardware.bind(iokit, "IOAVServiceCreateWithService", ptr, ptr, uint)(None, service)
        if service
        else None
    )
    if not av:
        return False
    write = hardware.bind(iokit, "IOAVServiceWriteI2C", status, ptr, uint, uint, ptr, uint)
    read = hardware.bind(iokit, "IOAVServiceReadI2C", status, ptr, uint, uint, ptr, uint)

    def send(*payload):
        _require_owner()
        frame = bytes((0x80 | len(payload), *payload))
        return write(
            av, 0x37, 0x51, frame + bytes([reduce(xor, frame, 0x6E ^ 0x51)]), len(frame) + 1
        )

    def get(code):
        reply = (ctypes.c_ubyte * 11)()
        while True:
            status = send(0x01, code)
            time.sleep(0.05)
            _require_owner()
            if (
                not status
                and not read(av, 0x37, 0x51, reply, len(reply))
                and not reduce(xor, reply, 0x50)
                and bytes(reply[:5]) == bytes((0x6E, 0x88, 2, 0, code))
            ):
                return reply[8] << 8 | reply[9]
            if op == "wake":
                return None  # Retry the wake write as well as the read.

    power = 4 if op == "standby" else 1
    while op == "wake" or get(0x60) & 0xFF == 0x19:
        if op != "probe":
            send(0x03, 0xD6, 0, power)
            time.sleep(0.5)
        if get(0xD6) == power:
            return True
        if (
            op != "standby"
        ):  # A lost standby write would leave the screen lit and unlocked, so retry until the alarm.
            break
    return False


def _ddc_transfer(op: str, fd: int) -> bool:
    signal.alarm(WAKE_SECONDS if op == "wake" else 5)
    if op != "wake":
        ids = hardware.external_display_ids(timeout=2)
        return bool(ids and len(ids) == 1 and _ddc_panel(op, next(iter(ids))))
    if (owed := _marker_state(fd)) != _WAKE:
        return owed == 0
    while (ids := hardware.external_display_ids(timeout=2)) != frozenset():
        _require_owner()
        if ids and all(
            [_ddc_panel(op, entry) for entry in ids]
        ):  # Do not skip later panels after a failure.
            _require_owner()
            if _marker_state(fd) == _WAKE:
                os.ftruncate(fd, 0)
                return True
            return False
        time.sleep(0.45)
    return False


def launch_ddc(op: str) -> subprocess.Popen | None:
    flags = os.O_RDWR if op == "wake" else os.O_RDWR | os.O_CREAT
    with _open_marker(flags) as fd:
        # Give the child only the bus lock. Lid/input polling never waits for this lock.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        owed = _marker_state(fd)
        if op == "wake" and owed == WAKE_AND_LOCK:
            raise OSError("Cannot wake the Dell display before requesting the session lock")
        if op == "standby":
            os.ftruncate(fd, WAKE_AND_LOCK)
        # Add exactly this package root; -S must not depend on venv site discovery.
        return subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                "-c",
                "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                "from tamper_lock.ddc import _helper; raise SystemExit(_helper())",
                str(Path(__file__).absolute().parents[1]),
                op,
                str(fd),
            ],
            pass_fds=(fd,),
            stderr=subprocess.DEVNULL,
        )


def stop_child(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.kill()
        child.wait(timeout=2)


def complete_wake(*, timeout: float | None = None) -> None:
    child = launch_ddc("wake")
    if child is None:
        raise OSError("Dell wake bus is busy")
    try:
        status = child.wait(timeout=WAKE_SECONDS + 1 if timeout is None else timeout)
    finally:
        stop_child(child)
    if status or wake_obligation():
        raise OSError(f"Dell wake was not confirmed (helper exit status {status})")


def _helper() -> int:
    """Run only in the child, with the bus file descriptor inherited from the parent."""
    try:
        op, fd = sys.argv[1:]
        return int(op not in ("probe", "wake", "standby") or not _ddc_transfer(op, int(fd)))
    except hardware.API_ERRORS:
        return 1
