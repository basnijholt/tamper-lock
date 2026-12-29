"""Exercise the HID input watcher and listen-only pointer tap."""

import gc
import plistlib
import signal
import threading
import unittest
import weakref
from unittest.mock import call, patch

from guard_fixtures import IdleFixture, MonitorFixture, manual_sample, mock_hold_apis

from tamper_lock import guard as tamper_lock
from tamper_lock import hardware


class InputTests(MonitorFixture, unittest.TestCase):
    def test_desktop_still_monitors_physical_idle(self):
        self.api.IORegistryEntryCreateCFProperty.return_value = None

        def touch():
            self.clock.return_value += 600
            self.emit(0x07)
            return 3

        with patch.object(hardware, "_is_desktop", return_value=True):
            self.stop_monitor(touch)
        self.lock.assert_called_once_with()
        self.api.IOConnectCallScalarMethod.assert_not_called()
        self.api.IOServiceOpen.assert_not_called()

    def test_lid_construction_failure_warns_once_and_still_watches_input(self):
        tamper_lock.ctypes.c_uint32.in_dll.side_effect = ValueError("mach_task_self_")

        def resume():
            self.clock.return_value = 1600
            self.emit(7)

        with self.assertLogs(level="WARNING") as log:
            self.observe(resume)
        self.assertEqual(
            log.output, ["WARNING:root:Lid sleep control unavailable: mach_task_self_"]
        )
        self.assertEqual(self.lid_commands(), [])
        self.lock.assert_called_once_with()

    def emit_pointer(self, kind, *, pid=0, state=1, user_data=0, dx=0, dy=0):
        fields = {4: dx, 5: dy, 41: pid, 42: user_data, 45: state}
        self.api.CGEventGetIntegerValueField.side_effect = lambda _event, field: fields[field]
        args = self.api.CGEventTapCreate.call_args
        self.assertIsNotNone(args, "CGEventTapCreate was not called")
        args.args[4](None, kind, 1, None)

    def test_callbacks_stay_alive_during_the_run_loop(self):
        callbacks = {}

        def register_hid(_manager, callback, _context):
            callbacks["HID"] = weakref.ref(callback)

        def create_tap(_location, _placement, _options, _mask, callback, _context):
            callbacks["pointer"] = weakref.ref(callback)
            return 2

        def check_callbacks():
            gc.collect()
            self.assertEqual(callbacks.keys(), {"HID", "pointer"})
            for source, ref in callbacks.items():
                self.assertIsNotNone(ref(), f"{source} callback was collected")

        # Mock call histories would keep the callbacks alive on their own.
        self.api.IOHIDManagerRegisterInputValueCallback = register_hid
        self.api.CGEventTapCreate = create_tap
        self.observe(check_callbacks)

    def test_slow_sample_does_not_block_input_or_act_after_stop(self):
        entered, release = threading.Event(), threading.Event()
        worker = None

        def read():
            nonlocal worker
            worker = threading.current_thread()
            entered.set()
            release.wait(timeout=5)
            return IdleFixture.undocked

        def arm():
            self.clock.return_value = 1600
            return 3

        def input_while_reading():
            self.assertTrue(entered.wait(timeout=5))
            self.emit(7)
            self.lock.assert_called_once_with()
            self.clock.return_value = (
                2200  # Eligible again, but the former read still occupies the slot.
            )
            return 3

        ticks = iter((arm, input_while_reading, lambda: 1))
        self.api.CFRunLoopRunInMode.side_effect = lambda *_: next(ticks)()
        try:
            with (
                patch.object(
                    tamper_lock, "_HardwareSample", wraps=tamper_lock._HardwareSample
                ) as samples,
                patch.object(tamper_lock, "read_hardware_state", side_effect=read),
                self.assertLogs(level="WARNING"),
            ):
                self.run_monitor()
            samples.assert_called_once()
            self.api.IOHIDManagerClose.assert_called_once()
            self.assertTrue(worker.is_alive())  # Stop did not wait on the reader.
        finally:
            release.set()
            if worker is not None:
                worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.lock.assert_called_once_with()

    def test_no_input_monitoring_access_runs_lid_control_without_opening_watchers(self):
        mock_hold_apis(self.api)
        self.api.CFBooleanGetValue.return_value = True
        self.api.IOHIDCheckAccess.return_value = 1
        waits = tamper_lock.time.sleep
        waits.side_effect = lambda _seconds: next(ticks)()
        ticks = iter(
            (
                lambda: self.api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0),
                lambda: signal.raise_signal(signal.SIGTERM),
            )
        )
        with self.assertLogs(level="WARNING") as log, self.assertRaises(SystemExit):
            self.run_monitor()
        self.assertEqual(len(log.output), 1)
        self.assertIn("Input Monitoring", log.output[0])
        self.api.IOHIDCheckAccess.assert_called_once_with(1)
        self.api.IOHIDManagerCreate.assert_not_called()
        self.api.CGEventTapCreate.assert_not_called()
        self.api.IOHIDRequestAccess.assert_not_called()
        self.api.CFRunLoopRunInMode.assert_not_called()
        self.assertEqual(waits.call_args_list, [call(1)] * 2)
        self.assertEqual(self.lid_commands(), [(12, 1)] * 2)
        self.lock.assert_not_called()

    def test_failed_open_warns_once_and_does_not_monitor(self):
        self.api.IOHIDManagerOpen.return_value = (
            -536870203
        )  # Signed kIOReturnExclusiveAccess (0xE00002C5).
        tamper_lock.time.sleep.side_effect = lambda _seconds: signal.raise_signal(signal.SIGTERM)
        with self.assertLogs(level="WARNING") as log, self.assertRaises(SystemExit):
            self.run_monitor()
        self.assertEqual(len(log.output), 1)
        self.assertIn("could not open physical HID devices (0xe00002c5)", log.output[0])
        self.lock.assert_not_called()
        self.api.CFRunLoopRunInMode.assert_not_called()

    def test_matches_only_physical_keyboards_and_mice_without_seizing(self):
        self.observe(lambda: None)
        api = self.api
        api.IOHIDManagerOpen.assert_called_once_with(api.IOHIDManagerCreate.return_value, 0)
        api.IOHIDManagerSetDeviceMatchingMultiple.assert_called_once_with(
            api.IOHIDManagerCreate.return_value,
            api.CFPropertyListCreateWithData.return_value,
        )
        matches = plistlib.loads(api.CFDataCreate.call_args.args[1])
        self.assertCountEqual(
            matches,
            [
                {"DeviceUsagePage": 1, "DeviceUsage": usage, "Transport": transport}
                for usage in (2, 6)
                for transport in (
                    "USB",
                    "Bluetooth",
                    "BluetoothLowEnergy",
                    "Bluetooth Low Energy",
                    "FIFO",
                    "SPI",
                )
            ],
        )

    def test_incidental_input_does_not_reset_idle(self):
        def activity():
            self.clock.return_value = 1599
            for event in (
                (1, 0x30, False, 40),
                (1, 0x32, True, 40),
                (12, None, False, 1),
                (12, 0x01, True, 1),
                (0xFF00, None, False, 1),
                (1, 0x31, True, 0),
                (7, None, False, 0),
                (9, None, False, 0),
            ):
                self.emit(*event)
            self.emit(7, result=1)
            self.lock.assert_not_called()
            self.clock.return_value = 1600
            self.emit(7)

        self.observe(activity)
        self.lock.assert_called_once_with()

    def test_each_physical_press_motion_and_scroll_locks_at_threshold(self):
        for page, axis in ((7, None), (9, None), (1, 0x30), (1, 0x31), (1, 0x38), (12, 0x238)):
            with self.subTest(page=page, axis=axis):
                self.clock.return_value = 1000
                self.lock.reset_mock()
                self.api.IOHIDElementGetUsage.reset_mock()

                def resume():
                    self.clock.return_value = 1600
                    self.emit(
                        page, axis, relative=axis is not None, amount=1 if axis is None else -1
                    )

                self.observe(resume)
                self.lock.assert_called_once_with()
                if axis is None:
                    self.api.IOHIDElementGetUsage.assert_not_called()

    def test_each_physical_pointer_event_locks_at_threshold(self):
        for kind, dx, dy in (
            (1, 0, 0),
            (3, 0, 0),
            (5, -1, 0),
            (5, 0, 1),
            (6, 0, 0),
            (22, 0, 0),
            (29, 0, 0),
        ):
            with self.subTest(kind=kind, dx=dx, dy=dy):
                self.clock.return_value = 1000
                self.lock.reset_mock()

                def resume():
                    self.clock.return_value = 1600
                    self.emit_pointer(kind, dx=dx, dy=dy)

                self.observe(resume)
                self.lock.assert_called_once_with()

    def test_trackpad_activity_prevents_false_lock_on_keyboard_input(self):
        def activity():
            self.clock.return_value = 1599
            self.emit_pointer(22)
            self.clock.return_value = 1600
            self.emit(7)

        self.observe(activity)
        self.lock.assert_not_called()

    def test_synthetic_events_and_zero_delta_moves_neither_lock_nor_reset_idle(self):
        def activity():
            for now in (1599, 1600):
                self.clock.return_value = now
                self.emit_pointer(1, pid=123)
                self.emit_pointer(22, state=0)
                self.emit_pointer(29, user_data=42)  # MindRoom desktop control stamps events.
                self.emit_pointer(5)
                self.lock.assert_not_called()
            self.emit(7)

        self.observe(activity)
        self.lock.assert_called_once_with()

    def test_disabled_notices_reenable_tap_without_counting_as_input(self):
        def activity():
            for now, kind in ((1599, 0xFFFFFFFE), (1600, 0xFFFFFFFF)):
                self.clock.return_value = now
                self.emit_pointer(kind)
                self.api.CGEventTapEnable.assert_called_once_with(2, True)
                self.api.CGEventTapEnable.reset_mock()
                self.lock.assert_not_called()
            self.emit(7)

        self.observe(activity)
        self.lock.assert_called_once_with()

    def test_failed_event_tap_warns_once_disables_hold_and_keyboard_still_locks(self):
        self.api.CGEventTapCreate.return_value = None
        mock_hold_apis(self.api)

        def completed_sample(started):
            return manual_sample(started, IdleFixture.open_on_ac)

        def tick(*_args):
            self.clock.return_value = max(1599, self.clock.return_value + 1)
            if self.clock.return_value == 1602:
                self.emit(7)
                raise KeyboardInterrupt
            return 3

        self.api.CFRunLoopRunInMode.side_effect = tick
        with (
            patch("subprocess.check_output", return_value=b"") as pmset,
            patch.object(tamper_lock, "_HardwareSample", side_effect=completed_sample) as samples,
            self.assertLogs(level="WARNING") as log,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_monitor()
        self.assertEqual(len(log.output), 1)
        self.assertIn("event tap", log.output[0])
        self.api.IOPMAssertionCreateWithName.assert_not_called()
        self.api.DisplayServicesGetBrightness.assert_not_called()
        self.api.DisplayServicesSetBrightness.assert_not_called()
        self.assertEqual(self.lid_commands(), [(12, 1)] * 4)
        self.assertEqual(samples.call_args_list, [call(1600), call(1601)])
        pmset.assert_not_called()
        self.lock.assert_called_once_with()

    def test_partial_tap_is_cleaned_up_before_the_run_loop(self):
        self.api.CFMachPortCreateRunLoopSource.return_value = None

        def check_cleanup():
            cleanup = [
                entry
                for entry in self.api.method_calls
                if entry in (call.CFMachPortInvalidate(2), call.CFRelease(2))
            ]
            self.assertEqual(cleanup, [call.CFMachPortInvalidate(2), call.CFRelease(2)])

        with self.assertLogs(level="WARNING"):
            self.observe(check_cleanup)

    def test_event_tap_is_listen_only_and_excludes_keyboards(self):
        self.observe(lambda: None)
        api = self.api
        api.CGEventTapCreate.assert_called_once()
        location, placement, options, mask, _, context = api.CGEventTapCreate.call_args.args
        self.assertEqual((location, placement, options, context), (0, 0, 1, None))
        self.assertEqual([kind for kind in range(64) if mask & (1 << kind)], [1, 3, 5, 6, 22, 29])
        api.CFMachPortCreateRunLoopSource.assert_called_once_with(None, 2, 0)
        api.CFRunLoopAddSource.assert_called_once_with(
            api.CFRunLoopGetCurrent.return_value, 3, self.mode
        )
        api.CFMachPortInvalidate.assert_called_once_with(2)
        api.CFRelease.assert_any_call(2)
        api.CFRelease.assert_any_call(3)
