"""Parse macOS hardware observations and track attachment changes."""

import plistlib
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from guard_fixtures import isolate_marker

from tamper_lock import guard as tamper_lock
from tamper_lock import hardware


class PlistTests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    def test_console_lock(self):
        remote = {"kCGSSessionOnConsoleKey": False, "CGSSessionScreenIsLocked": True}
        console = {"kCGSSessionOnConsoleKey": 1}
        for entries, expected in (
            ([remote, dict(console, CGSSessionScreenIsLocked=True)], True),
            ([remote, dict(console, CGSSessionScreenIsLocked=False)], False),
            ([remote, console], False),
            ([remote], True),
            ([], True),
        ):
            with self.subTest(entries=entries):
                self.assertIs(hardware._parse_screen_locked({"IOConsoleUsers": entries}), expected)
        self.assertIs(hardware._parse_screen_locked({}), True)
        self.assertIsNone(hardware._parse_screen_locked(None))

    def test_console_user_matches_nonroot_effective_uid(self):
        with patch.object(hardware.os, "stat") as stat:
            stat.return_value.st_uid = 501
            with patch.object(hardware.os, "geteuid", return_value=501):
                self.assertTrue(hardware.is_console_user())
                stat.side_effect = OSError
                self.assertFalse(hardware.is_console_user())
            stat.side_effect = None
            with patch.object(hardware.os, "geteuid", return_value=502):
                self.assertFalse(hardware.is_console_user())
            stat.return_value.st_uid = 0
            with patch.object(hardware.os, "geteuid", return_value=0):
                self.assertFalse(hardware.is_console_user())

    def test_clamshell_and_battery(self):
        for key in ("AppleClamshellState", "ExternalConnected"):
            for value, expected in ((True, True), (False, False), ("false", None)):
                with self.subTest(key=key, value=value):
                    self.assertIs(hardware._parse_first_bool([{key: value}], key), expected)
            self.assertIsNone(hardware._parse_first_bool([], key))
            self.assertIsNone(hardware._parse_first_bool([{}], key))

    @patch("subprocess.check_output")
    def test_ioreg_reads_plist(self, output):
        entries = [{"AppleClamshellState": True}]
        output.return_value = plistlib.dumps(entries)
        self.assertEqual(hardware._read_ioreg("-r", "-k", "AppleClamshellState"), entries)
        self.assertEqual(
            output.call_args.args[0],
            ["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "1", "-a"],
        )
        self.assertEqual(output.call_args.kwargs["timeout"], 5)

    @patch("subprocess.check_output")
    def test_ioreg_read_failure(self, output):
        for data in (b"not a plist", b"<?xml version='1.0'?><plist><dict>"):
            output.return_value = data
            self.assertIsNone(hardware._read_ioreg("-n", "Root"))
        for error in (
            OSError(),
            subprocess.TimeoutExpired("ioreg", 5),
            subprocess.CalledProcessError(1, "ioreg"),
        ):
            output.side_effect = error
            self.assertIsNone(hardware._read_ioreg("-n", "Root"))

    def test_desktop_requires_positive_firmware_or_model_evidence(self):
        for registry, model, expected in (
            ([{"product-name": b"Mac Studio\0"}], b"Mac14,13\n", True),
            ([{"product-name": b"Mac mini\0"}], b"Mac16,10\n", True),
            ([{"product-name": b"MacBook Pro\0"}], b"Mac16,1\n", False),
            (None, b"Macmini8,1\n", True),
            (None, b"iMacPro1,1\n", True),
            (None, b"MacBookAir10,1\n", False),
            ([], b"Mac14,13\n", False),
            (None, OSError(), False),
        ):
            with (
                self.subTest(registry=registry, model=model),
                patch.object(hardware, "_read_ioreg", return_value=registry),
                patch("subprocess.check_output") as output,
            ):
                if isinstance(model, OSError):
                    output.side_effect = model
                else:
                    output.return_value = model
                self.assertIs(hardware._is_desktop(), expected)

    @patch("subprocess.check_output")
    def test_first_touch_allows_five_seconds_to_read_console(self, output):
        output.return_value = plistlib.dumps(
            {"IOConsoleUsers": [{"kCGSSessionOnConsoleKey": True}]}
        )
        with (
            patch.object(tamper_lock.time, "monotonic", side_effect=(1000, 1600)),
            patch.object(hardware, "is_console_user", return_value=True),
            patch.object(tamper_lock, "note_session_locked"),
            patch.object(tamper_lock, "_lock_screen") as lock,
        ):
            tamper_lock.PhysicalIdle(dry_run=False).input()
        output.assert_called_once_with(
            ["/usr/sbin/ioreg", "-n", "Root", "-d", "1", "-a"], stderr=subprocess.DEVNULL, timeout=5
        )
        lock.assert_called_once_with()


class TransitionTests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    ready = tamper_lock.HardwareState(screen_locked=False, lid_closed=True, ac_connected=True)
    opened = replace(ready, lid_closed=False)
    unplugged = replace(ready, ac_connected=False)
    changed = replace(ready, lid_closed=False, ac_connected=False)

    def test_edges(self):
        for prev, curr, reason in (
            (None, self.changed, None),
            (self.ready, self.opened, "lid opened"),
            (self.opened, self.opened, None),
            (self.ready, self.unplugged, None),
            (self.opened, self.changed, "AC power disconnected"),
            (self.unplugged, self.unplugged, None),
        ):
            with self.subTest(prev=prev, curr=curr):
                self.assertEqual(hardware.evaluate_transition(prev, curr), (curr, reason))

    def test_transient_missing_fields(self):
        for prev in (self.ready, self.changed):
            curr = replace(prev, lid_closed=None, ac_connected=None)
            tracked, reason = hardware.evaluate_transition(prev, curr)
            self.assertEqual((tracked, reason), (prev, None))
            self.assertEqual(hardware.evaluate_transition(tracked, prev), (prev, None))
        unknown = replace(self.ready, lid_closed=None, ac_connected=None)
        self.assertEqual(hardware.evaluate_transition(unknown, self.changed), (self.changed, None))


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    display = {"Location": "External", "IORegistryEntryID": 101}
    keyboard = {
        "Transport": "USB",
        "PrimaryUsagePage": 1,
        "PrimaryUsage": 6,
        "IORegistryEntryID": 102,
    }
    composite = {
        "Transport": "USB",
        "PrimaryUsagePage": 12,
        "PrimaryUsage": 1,
        "DeviceUsagePairs": [{"DeviceUsagePage": 1, "DeviceUsage": 6}],
        "IORegistryEntryID": 103,
    }
    evaluate = staticmethod(hardware.evaluate_transition)

    @staticmethod
    def sample(*, locked=False, closed=True, **probes):
        console = {"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": locked}
        plists = {
            "Root": b"" if locked is None else {"IOConsoleUsers": [console]},
            "AppleClamshellState": b"" if closed is None else [{"AppleClamshellState": closed}],
            "AppleSmartBattery": [{"ExternalConnected": True}],
            "DCPAVServiceProxy": b"",  # No matching services produces no stdout, not an empty plist.
            **probes,
        }

        def ioreg(argv, **_kwargs):
            data = plists.get(argv[-4], [])
            if isinstance(data, subprocess.SubprocessError):
                raise data
            return data if isinstance(data, bytes) else plistlib.dumps(data)

        with patch("subprocess.check_output", side_effect=ioreg):
            return hardware.read_hardware_state()

    def test_physical_hardware_edges(self):
        empty = self.sample(closed=False)
        for probe, device, label in (
            ("DCPAVServiceProxy", self.display, "external display"),
            ("IOHIDInterface", self.keyboard, "external keyboard or mouse"),
            ("IOHIDInterface", self.composite, "external keyboard or mouse"),
            (
                "IOThunderboltSwitch",
                {"Route String": 1, "IORegistryEntryID": 104},
                "Thunderbolt dock",
            ),
        ):
            with self.subTest(probe=probe, device=device):
                attached = self.sample(closed=False, **{probe: [device]})
                replacement = dict(device, IORegistryEntryID=105)
                second = self.sample(closed=False, **{probe: [device, replacement]})
                swapped = self.sample(closed=False, **{probe: [replacement]})
                self.assertEqual(self.evaluate(empty, attached), (attached, f"{label} attached"))
                self.assertEqual(self.evaluate(attached, attached), (attached, None))
                self.assertEqual(self.evaluate(attached, second), (second, f"{label} attached"))
                self.assertEqual(self.evaluate(attached, swapped), (swapped, f"{label} attached"))
                self.assertEqual(self.evaluate(second, attached), (attached, f"{label} detached"))
                self.assertEqual(self.evaluate(attached, empty), (empty, f"{label} detached"))
                self.assertEqual(self.evaluate(empty, empty), (empty, None))

    def test_addition_takes_precedence_over_detachment(self):
        display = self.sample(DCPAVServiceProxy=[self.display])
        keyboard = self.sample(IOHIDInterface=[self.keyboard])
        self.assertEqual(
            self.evaluate(display, keyboard), (keyboard, "external keyboard or mouse attached")
        )

    def test_ignores_embedded_displays_nonphysical_hid_and_host_switches(self):
        ignored = self.sample(
            DCPAVServiceProxy=[dict(self.display, Location="Embedded")],
            IOHIDInterface=[
                dict(self.keyboard, **{"Built-In": True}),
                dict(self.keyboard, Transport="SPI"),
                dict(self.keyboard, Transport="Virtual"),
                dict(self.keyboard, Transport="Bluetooth", PrimaryUsage=2),
                dict(self.composite, Transport="Bluetooth Low Energy"),
                dict(self.composite, Transport="BluetoothLowEnergy"),
                dict(self.keyboard, PrimaryUsage=4),
                dict(self.keyboard, PrimaryUsagePage=12),
            ],
            IOThunderboltSwitch=[{"Route String": 0, "IORegistryEntryID": 104}],
        )
        empty = self.sample()
        self.assertEqual(ignored, empty)
        self.assertEqual(self.evaluate(None, ignored), (empty, None))

    def test_missing_probe_does_not_hide_other_additions_or_reset_tracking(self):
        empty = self.sample()
        initial = self.sample(DCPAVServiceProxy=[self.display])
        attached = self.sample(DCPAVServiceProxy=[self.display], IOHIDInterface=[self.keyboard])
        detached = self.sample(IOHIDInterface=[self.keyboard])
        for unavailable in (
            b"invalid plist",
            {"Location": "External"},
            [{"Location": "External"}],
            subprocess.CalledProcessError(1, "ioreg"),
        ):
            with self.subTest(unavailable=unavailable):
                partial = self.sample(DCPAVServiceProxy=unavailable, IOHIDInterface=[self.keyboard])
                first = self.sample(DCPAVServiceProxy=unavailable)
                self.assertEqual(self.evaluate(first, empty), (empty, None))
                self.assertEqual(
                    self.evaluate(initial, partial),
                    (attached, "external keyboard or mouse attached"),
                )
                tracked, reason = self.evaluate(attached, partial)
                self.assertEqual((tracked, reason), (attached, None))
                self.assertEqual(
                    self.evaluate(tracked, detached), (detached, "external display detached")
                )
