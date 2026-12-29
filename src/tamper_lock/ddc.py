"""Serialized DDC helper and its wake-obligation marker."""

import ctypes
import fcntl
import os
import signal
import subprocess
import sys
import time
from functools import reduce
from operator import xor
from pathlib import Path

from .hardware import IOKIT, bind, external_display_ids, is_console_user

# Serializes DDC transfers. Its size says what a dark external display is owed; zero is nothing.
DDC_LOCK = Path.home() / ".tamper-lock-ddc.lock"
WAKE_AND_LOCK, WAKE = 1, 2


def _ddc_panel(op: str, entry: int) -> bool:
    # Based on the MIT-licensed Dell DDC probe.
    ptr, uint, status = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    iokit = ctypes.CDLL(IOKIT)
    match = bind(iokit, "IORegistryEntryIDMatching", ptr, ctypes.c_uint64)(entry)
    service = bind(iokit, "IOServiceGetMatchingService", uint, uint, ptr)(0, match) if match else 0
    av = (
        bind(iokit, "IOAVServiceCreateWithService", ptr, ptr, uint)(None, service)
        if service
        else None
    )
    if not av:
        return False
    write = bind(iokit, "IOAVServiceWriteI2C", status, ptr, uint, uint, ptr, uint)
    read = bind(iokit, "IOAVServiceReadI2C", status, ptr, uint, uint, ptr, uint)

    def send(*payload):
        if not is_console_user():
            raise RuntimeError("console user changed during DDC transfer")
        frame = bytes((0x80 | len(payload), *payload))
        return write(
            av, 0x37, 0x51, frame + bytes([reduce(xor, frame, 0x6E ^ 0x51)]), len(frame) + 1
        )

    def get(code):
        reply = (ctypes.c_ubyte * 11)()
        while True:
            status = send(0x01, code)
            time.sleep(0.05)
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
    signal.alarm(20 if op == "wake" else 5)
    if op != "wake":
        ids = external_display_ids(timeout=2)
        return bool(ids and len(ids) == 1 and _ddc_panel(op, next(iter(ids))))
    fcntl.flock(fd, fcntl.LOCK_EX)
    if not os.fstat(fd).st_size:
        return True
    while (ids := external_display_ids(timeout=2)) != frozenset():
        if ids and all(
            [_ddc_panel(op, entry) for entry in ids]
        ):  # Do not skip later panels after a failure.
            os.ftruncate(fd, 0)
            return True
        time.sleep(0.45)
    return False


def launch_ddc(op: str, *, live_fd: int | None = None) -> subprocess.Popen | None:
    with DDC_LOCK.open("a") as bus:
        fd = bus.fileno()
        # Reserve the bus before spawning so a shutdown wake can never overtake standby.
        if op != "wake":
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None  # Try again on a later poll.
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
            # Keep machine ownership until the helper exits, even if the guard has stopped.
            pass_fds=(fd,) if live_fd is None else (fd, live_fd),
            stderr=subprocess.DEVNULL,
            start_new_session=op == "wake",
        )


def _helper() -> int:
    """Run only in the child, with the bus file descriptor inherited from the parent."""
    try:
        op, fd = sys.argv[1:]
        return int(op not in ("probe", "wake", "standby") or not _ddc_transfer(op, int(fd)))
    except (OSError, AttributeError, ctypes.ArgumentError, RuntimeError, ValueError):
        return 1
