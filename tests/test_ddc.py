"""Exercise the Dell monitor helper and its serialized bus."""

import ctypes
import fcntl
import os
import signal
import time
import unittest
from unittest.mock import Mock, call, patch

from guard_fixtures import isolate_marker

from tamper_lock import ddc, hardware


class DDCTests(unittest.TestCase):
    def setUp(self):
        self.marker = isolate_marker(self)

    def test_ddc_reserves_the_bus_before_spawn_and_passes_only_that_lock(self):
        api = Mock()
        api.bus.__enter__ = Mock(return_value=9)
        api.bus.__exit__ = Mock(return_value=False)
        with (
            patch.object(ddc, "_open_marker", return_value=api.bus),
            patch.object(ddc, "_marker_state", return_value=0),
            patch.object(os, "ftruncate", api.write),
            patch.object(fcntl, "flock", api.flock),
            patch("subprocess.Popen", api.launch),
        ):
            ddc.launch_ddc("standby")
            ddc.launch_ddc("wake")
            calls = [c for c in api.mock_calls if c[0] in ("flock", "write", "launch")]
            self.assertEqual([c[0] for c in calls], ["flock", "write", "launch", "flock", "launch"])
            self.assertEqual(calls[0].args, (9, fcntl.LOCK_EX | fcntl.LOCK_NB))
            self.assertEqual(calls[1], call.write(9, 1))
            self.assertEqual(calls[2].kwargs["pass_fds"], (9,))
            self.assertEqual(calls[3], calls[0])
            self.assertEqual(calls[4].kwargs["pass_fds"], (9,))
            self.assertFalse(calls[4].kwargs.get("start_new_session", False))
            api.flock.side_effect = BlockingIOError
            api.launch.reset_mock()
            self.assertIsNone(ddc.launch_ddc("standby"))
            api.launch.assert_not_called()

    def test_probe_and_standby_retry_until_confirmed_but_never_on_another_input(self):
        api = Mock()
        api.IOAVServiceWriteI2C.return_value = 0

        def read(_av, _address, _data_address, reply, _size):
            code, current, valid = next(replies)
            frame = [0x6E, 0x88, 2, 0, code, 0, 0, 0, current >> 8, current & 0xFF]
            checksum = 0x50
            for byte in frame:
                checksum ^= byte
            reply[:] = [*frame, checksum ^ int(not valid)]
            return 0

        api.IOAVServiceReadI2C.side_effect = read
        with (
            patch.object(hardware, "external_display_ids", return_value=frozenset({102})),
            patch.object(hardware, "is_console_user", return_value=True),
            patch.object(ctypes, "CDLL", return_value=api),
            patch.object(signal, "alarm"),
            patch.object(time, "sleep"),
        ):
            source, power, standby = b"\x01\x60", b"\x01\xd6", b"\x03\xd6\x00\x04"
            for op, power_replies, expected in (
                ("probe", [(0xD6, 1, False)] * 2 + [(0xD6, 1, True)], [power] * 3),
                # The first standby write is lost, and the Dell answers badly while it goes dark.
                (
                    "standby",
                    [(0xD6, 1, True), (0x60, 0x1919, True), (0xD6, 4, False), (0xD6, 4, True)],
                    [standby, power, source, standby, power, power],
                ),
            ):
                replies = iter([(0x60, 0x1919, False)] * 2 + [(0x60, 0x1919, True)] + power_replies)
                api.IOAVServiceWriteI2C.reset_mock()
                self.assertTrue(ddc._ddc_transfer(op, 0))
                frames = [c.args[3][1:-1] for c in api.IOAVServiceWriteI2C.call_args_list]
                self.assertEqual(frames, [source] * 3 + expected)
            replies = iter([(0x60, 0x1918, True)])
            api.IOAVServiceWriteI2C.reset_mock()
            self.assertFalse(ddc._ddc_transfer("standby", 0))
            api.IOAVServiceWriteI2C.assert_called_once()

    def test_ddc_helper_does_not_write_after_console_handoff_or_parent_exit(self):
        for pid, on_console in ((100, False), (1, True)):
            with (
                self.subTest(pid=pid, on_console=on_console),
                patch.object(ctypes, "CDLL") as cdll,
                patch.object(hardware, "is_console_user", return_value=on_console),
                patch.object(os, "getppid", return_value=pid),
                self.assertRaisesRegex(RuntimeError, "guard exited or console user changed"),
            ):
                ddc._ddc_panel("wake", 101)
            cdll.return_value.IOAVServiceWriteI2C.assert_not_called()

    def test_wake_retries_after_i2c_failure_and_preserves_debt_if_the_display_disappears(self):
        wake_due = b"\0\0"  # The lock was requested, but the display is still dark.
        self.marker.write_bytes(wake_due)
        attached = frozenset({101})
        api = Mock()
        api.IOAVServiceWriteI2C.side_effect = (0, 0, 0, 0)
        failures = iter((-1, -1))

        def failed_read(_av, _address, _data_address, reply, _size):
            # Even a valid-looking power-on reply must be ignored when I2C reports failure.
            reply[:] = bytes.fromhex("6e 88 02 00 d6 00 00 00 00 01 63")
            return next(failures)

        api.IOAVServiceReadI2C.side_effect = failed_read
        with (
            self.marker.open("r+b") as bus,
            patch.object(
                hardware, "external_display_ids", side_effect=(attached, attached, frozenset())
            ),
            patch.object(hardware, "is_console_user", return_value=True),
            patch.object(os, "getppid", return_value=100),
            patch.object(ctypes, "CDLL", return_value=api),
            patch.object(signal, "alarm"),
            patch.object(time, "sleep"),
        ):
            self.assertFalse(ddc._ddc_transfer("wake", bus.fileno()))
        frames = [c.args[3][1:-1] for c in api.IOAVServiceWriteI2C.call_args_list]
        self.assertEqual(frames, [b"\x03\xd6\x00\x01", b"\x01\xd6"] * 2)
        self.assertEqual(self.marker.read_bytes(), wake_due)

    def test_wake_on_reserved_bus_retries_all_discovered_displays(self):
        api = Mock()
        api.external_display_ids.side_effect = (frozenset({101}), frozenset({102, 103}))
        api.ddc_panel.side_effect = (False, True, True)
        with (
            patch.object(hardware, "external_display_ids", api.external_display_ids),
            patch.object(ddc, "_ddc_panel", api.ddc_panel),
            patch.object(hardware, "is_console_user", return_value=True),
            patch.object(ddc, "_marker_state", return_value=2),
            patch.object(os, "ftruncate", api.clear),
            patch.object(signal, "alarm", api.alarm),
            patch.object(time, "sleep", api.sleep),
        ):
            self.assertTrue(ddc._ddc_transfer("wake", 9))
        self.assertEqual(api.mock_calls[0], call.alarm(20))
        self.assertEqual(api.mock_calls[-1], call.clear(9, 0))
        self.assertEqual(api.ddc_panel.call_args_list[0], call("wake", 101))
        self.assertCountEqual(
            api.ddc_panel.call_args_list[1:], [call("wake", 102), call("wake", 103)]
        )
