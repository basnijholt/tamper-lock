"""Fake macOS APIs, clocks and isolated Dell markers for guard tests."""

import ctypes
import itertools
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from tamper_lock import ddc, hardware, monitor
from tamper_lock import guard as tamper_lock

HOSTED_MACOS = sys.platform == "darwin" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
AC_ASSERTION_TYPE = 3
AC_ASSERTION = 43


def isolate_marker(test):
    marker = Path(test.enterContext(tempfile.TemporaryDirectory())) / "ddc.lock"
    test.enterContext(patch.object(ddc, "_DDC_LOCK", marker))
    return marker


def then_repeat(*values):
    return itertools.chain(values, itertools.repeat(values[-1]))


def online_displays(*ids):
    def read(_limit, entries, count):
        entries[: len(ids)], count._obj.value = ids, len(ids)
        return 0

    return read


def mock_display_registry(api):
    def matching_services(_port, _matching, iterator):
        iterator._obj.value = 31
        return api.IOServiceGetMatchingServices.return_value

    api.IOServiceGetMatchingServices.__name__ = "IOServiceGetMatchingServices"
    api.IOServiceGetMatchingServices.return_value = 0
    api.IOServiceGetMatchingServices.side_effect = matching_services
    api.IOIteratorNext.return_value = 0


def mock_hold_apis(api):
    def fill(value):
        def read(*args):
            args[-1]._obj.value = value
            return 0

        return read

    def create(assertion_type, _level, _name, result):
        result._obj.value = AC_ASSERTION if assertion_type == AC_ASSERTION_TYPE else 42
        return 0

    strings = {
        b"PreventUserIdleDisplaySleep": 1,
        b"Physical idle lock": 2,
        b"PreventSystemSleep": AC_ASSERTION_TYPE,
        b"Closed lid AC recovery": 4,
    }
    api.CFStringCreateWithCString.side_effect = lambda _alloc, text, _encoding: strings.get(
        text, text
    )
    if api.CGGetOnlineDisplayList.side_effect is None:
        api.CGGetOnlineDisplayList.side_effect = online_displays(8)
        api.CGDisplayIsBuiltin.return_value = True
    api.IOPMAssertionCreateWithName.side_effect = create
    api.IOPMAssertionCreateWithName.__name__ = "IOPMAssertionCreateWithName"
    api.IOPMAssertionRelease.__name__ = "IOPMAssertionRelease"
    api.IOPMAssertionRelease.return_value = api.DisplayServicesSetBrightness.return_value = 0
    api.DisplayServicesGetBrightness.side_effect = fill(0.625)


def mock_panel(test, api):
    marker = isolate_marker(test)
    marker.touch()

    def launch(op):
        api.ddc(op)
        if op == "standby":
            marker.write_bytes(b"\0")
        return Mock(**{"poll.side_effect": lambda: finish(op)})

    def finish(op):
        result = api.ddc_result(op)
        if op == "wake" and result == 0:
            marker.write_bytes(b"")
        return result

    api.ddc_result.side_effect = lambda op: int(op != "wake")
    return test.enterContext(patch.object(tamper_lock, "_launch_ddc", side_effect=launch))


def manual_sample(started, state=None):
    sample = Mock(started=started, outdated=False, state=state)
    sample.is_alive.return_value = state is None
    return sample


class IdleFixture:
    docked = hardware.HardwareState(False, True, True, external_displays=frozenset({101}))
    undocked = replace(docked, external_displays=frozenset())
    open_on_ac = replace(undocked, lid_closed=False)

    def setUp(self):
        self.clock = self.enterContext(patch.object(time, "monotonic", return_value=1000))
        self.console = self.enterContext(
            patch.object(hardware, "read_screen_locked", return_value=False)
        )
        self.enterContext(patch.object(hardware, "is_console_user", return_value=True))
        self.pmset = self.enterContext(patch("subprocess.check_output", return_value=b""))
        self.lock = self.enterContext(patch.object(tamper_lock, "_lock_screen"))
        self.idle = tamper_lock.PhysicalIdle(dry_run=False)
        self.samples = self.enterContext(
            patch.object(tamper_lock, "_HardwareSample", side_effect=manual_sample)
        )
        mock_panel(self, Mock())

    def poll_at(self, now, completed=None, *, locked=False, allow_hold=True):
        if completed is not None:
            self.assertIsNotNone(self.idle.sample, "no in-flight sample to complete")
            self.idle.sample.state = completed
            self.idle.sample.is_alive.return_value = False
        self.clock.return_value = now
        self.console.return_value = locked
        self.idle.poll_hardware(allow_hold=allow_hold)

    def input_at(self, now):
        self.clock.return_value = now
        self.idle.input()

    def hold_apis(self):
        cdll = self.enterContext(patch.object(ctypes, "CDLL"))
        mock_hold_apis(cdll.return_value)
        return cdll


class LidFixture(IdleFixture):
    def real_mock_lid(self, api, *, closed=True):
        mock_display_registry(api)
        api.IOPSGetTimeRemainingEstimate.return_value = -2.0
        api.CFBooleanGetValue.return_value = closed
        api.CFGetTypeID.return_value = api.CFBooleanGetTypeID.return_value = 21
        api.IOServiceOpen.return_value = api.IOConnectCallScalarMethod.return_value = 0
        with patch.object(ctypes.c_uint32, "in_dll", return_value=4):
            self.idle.lid = hardware.LidControl(api, api, dry_run=False)


class MonitorFixture:
    def setUp(self):
        self.active_console = self.enterContext(
            patch.object(hardware, "is_console_user", return_value=True)
        )
        self.api = self.enterContext(patch.object(ctypes, "CDLL")).return_value
        mock_display_registry(self.api)
        self.mode = self.enterContext(patch.object(ctypes.c_void_p, "in_dll")).return_value
        self.enterContext(patch.object(ctypes.c_uint32, "in_dll", return_value=4))
        self.console = self.enterContext(
            patch.object(hardware, "read_screen_locked", return_value=False)
        )
        self.enterContext(
            patch.object(
                hardware, "read_hardware_state", side_effect=AssertionError("unstubbed probe")
            )
        )
        self.clock = self.enterContext(patch.object(time, "monotonic", return_value=1000))
        self.lock = self.enterContext(patch.object(tamper_lock, "_lock_screen"))
        self.api.IOHIDCheckAccess.return_value = self.api.IOHIDManagerOpen.return_value = 0
        self.api.CFRunLoopRunInMode.return_value = (
            1  # Prevent a hang if a failed open still enters the loop.
        )
        self.api.CGEventTapCreate.return_value = 2
        self.api.CFMachPortCreateRunLoopSource.return_value = 3
        self.api.IOPSGetTimeRemainingEstimate.return_value = -2.0
        self.api.IOServiceOpen.return_value = self.api.IOConnectCallScalarMethod.return_value = 0
        self.api.IOConnectCallScalarMethod.__name__ = "IOConnectCallScalarMethod"
        self.api.CFBooleanGetValue.return_value = False
        self.api.CFGetTypeID.return_value = self.api.CFBooleanGetTypeID.return_value = 21
        self.api.CGGetOnlineDisplayList.side_effect = online_displays(8)
        self.api.CGDisplayIsBuiltin.return_value = True
        mock_panel(self, self.api)
        # Stop-time recovery uses ddc.launch_ddc rather than the polling mock above.
        self.enterContext(
            patch.object(ddc, "launch_ddc", side_effect=AssertionError("unstubbed DDC helper"))
        )
        self.enterContext(patch.object(time, "sleep"))

    def run_monitor(self, *, dry_run=False):
        monitor.run_physical_idle(
            tamper_lock.PhysicalIdle(
                dry_run=dry_run, settings=tamper_lock.Settings(dell_standby=True)
            ),
            managed=True,
        )

    def lid_commands(self):
        return [
            (entry.args[1], entry.args[2][0])
            for entry in self.api.IOConnectCallScalarMethod.call_args_list
        ]

    def stop_monitor(self, *ticks, dry_run=False):
        steps = iter((*ticks, 1))

        def tick(*_args):
            step = next(steps)
            return step() if callable(step) else step

        self.api.CFRunLoopRunInMode.side_effect = tick
        with self.assertLogs(level="INFO") as log:
            self.run_monitor(dry_run=dry_run)
        return "\n".join(log.output)

    def observe(self, activity):
        def run_loop(*_args):
            activity()
            raise KeyboardInterrupt

        self.api.CFRunLoopRunInMode.side_effect = run_loop
        with self.assertRaises(KeyboardInterrupt):
            self.run_monitor()

    def emit(self, page, usage=None, relative=False, amount=1, *, result=0):
        self.api.IOHIDElementGetUsagePage.return_value = page
        self.api.IOHIDElementGetUsage.return_value = usage
        self.api.IOHIDElementIsRelative.return_value = relative
        self.api.IOHIDValueGetIntegerValue.return_value = amount
        callback = self.api.IOHIDManagerRegisterInputValueCallback.call_args.args[1]
        callback(None, result, None, 1)
