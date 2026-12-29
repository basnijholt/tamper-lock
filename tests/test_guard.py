"""Exercise physical idle, hardware samples and the built-in display hold."""

import os
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import call, patch

from guard_fixtures import IdleFixture, isolate_marker

from tamper_lock import cli, hardware, monitor
from tamper_lock import guard as tamper_lock


class PollDecisionTests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    def test_hardware_sweep_starts_at_half_idle_only_when_the_hold_is_allowed(self):
        for elapsed, hold, expected in (
            (300.49, True, (False, False)),
            (300.50, True, (True, False)),
            (600.99, False, (False, False)),
            (601, False, (True, True)),
            (601, True, (True, True)),
        ):
            with self.subTest(elapsed=elapsed, allow_hold=hold):
                self.assertEqual(
                    tamper_lock._idle_thresholds(elapsed, 601, allow_hold=hold), expected
                )

    def test_display_sample_needs_confirmed_ac_and_a_known_count(self):
        powered = hardware.HardwareState(False, False, True, external_displays=frozenset({7}))
        for sample, count in (
            (None, None),
            (replace(powered, ac_connected=None), None),
            (replace(powered, ac_connected=False), None),
            (replace(powered, external_displays=None), None),
            (replace(powered, external_displays=frozenset()), 0),
            (powered, 1),
            (replace(powered, external_displays=frozenset({7, 8})), 2),
        ):
            with self.subTest(sample=sample):
                self.assertEqual(tamper_lock._sampled_display_count_on_ac(sample), count)


class PhysicalIdleTests(IdleFixture, unittest.TestCase):
    def test_only_input_at_threshold_locks_once_before_a_burst(self):
        self.input_at(1599)
        self.lock.assert_not_called()
        self.clock.return_value = 2199
        self.idle.check_console()
        self.lock.assert_not_called()
        self.lock.side_effect = lambda: self.idle.input() if self.lock.call_count == 1 else None
        self.idle.input()
        self.lock.assert_called_once_with()
        self.input_at(2200)
        self.lock.assert_called_once_with()

    def test_continued_use_does_not_probe_console_from_input(self):
        for now in range(1000, 6000, 599):
            self.input_at(now)
        self.console.assert_not_called()
        self.lock.assert_not_called()

    def test_native_lock_and_unlock_without_hid_resets_idle(self):
        self.clock.return_value = 1600
        self.console.return_value = True
        self.idle.check_console()
        self.console.return_value = None
        self.idle.check_console()
        self.clock.return_value = 2500
        self.console.return_value = False
        self.idle.check_console()
        self.input_at(2501)
        self.lock.assert_not_called()
        self.input_at(3101)
        self.lock.assert_called_once_with()

    def test_first_input_can_be_the_first_unlocked_observation(self):
        self.console.return_value = True
        self.idle.check_console()
        self.console.return_value = False
        self.input_at(2000)
        self.lock.assert_not_called()

    def test_locked_or_unknown_is_not_an_unlocked_session_and_does_not_queue(self):
        for screen_locked in (True, None):
            with self.subTest(screen_locked=screen_locked):
                self.clock.return_value = 1000
                self.idle = tamper_lock.PhysicalIdle(dry_run=False)
                self.console.return_value = screen_locked
                self.input_at(1600)
                self.console.return_value = False
                self.input_at(1601)
                self.lock.assert_not_called()

    def test_dry_run_reports_without_locking(self):
        def resume(idle, *, managed):
            self.assertFalse(managed)
            self.clock.return_value = 1600
            idle.input()

        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(os, "geteuid", return_value=501),
            patch.object(monitor, "run_physical_idle", side_effect=resume),
            self.assertLogs(level="INFO") as log,
        ):
            cli.main(["run", "--dry-run"])
        self.assertIn("Would lock", log.output[0])
        self.lock.assert_not_called()

    def test_hardware_uses_existing_dock_as_baseline_at_full_idle(self):
        self.poll_at(1299)
        self.samples.assert_not_called()
        self.poll_at(1600)
        self.poll_at(1601, replace(self.docked, lid_closed=None))
        self.poll_at(1602, self.docked)
        self.poll_at(1603, replace(self.docked, external_displays=None))
        self.lock.assert_not_called()  # Neither lid recovery nor a failed device probe is an edge.
        self.poll_at(1604, self.undocked)
        self.lock.assert_called_once_with()
        self.input_at(1604)
        self.lock.assert_called_once_with()

    def test_hardware_dry_run_reports_attachment(self):
        self.idle.dry_run = True
        self.poll_at(1600)
        self.poll_at(1601, self.undocked)
        with self.assertLogs(level="INFO") as log:
            self.poll_at(1602, self.docked)
        self.assertIn("Would lock: external display attached", log.output[0])
        self.lock.assert_not_called()

    def test_slow_unrelated_probe_does_not_hide_persistent_ac_loss(self):
        powered = replace(self.docked, lid_closed=False, thunderbolt_docks=frozenset({102}))
        unplugged = replace(powered, ac_connected=False)
        self.poll_at(1598)
        self.poll_at(1599, powered)
        self.poll_at(1600)
        self.poll_at(1601)  # AC disconnects while the read started at 599 s is still in flight.
        self.poll_at(
            1602, replace(unplugged, thunderbolt_docks=None)
        )  # Stale; keep the powered baseline.
        self.lock.assert_not_called()
        self.assertEqual(self.idle.hardware, powered)
        with self.assertLogs(level="INFO") as log:
            self.poll_at(1603, unplugged)
        self.assertIn("Locking: AC power disconnected", log.output[0])
        self.lock.assert_called_once_with()

    def test_unreadable_console_discards_sweep_but_not_baseline(self):
        self.poll_at(1600)
        self.poll_at(1601, self.docked)
        self.poll_at(1602, locked=None)
        self.assertEqual(self.samples.call_count, 2)
        self.poll_at(
            1603, self.undocked
        )  # Started before the gap; do not act on it even after recovery.
        self.lock.assert_not_called()
        self.poll_at(1604, self.undocked)
        self.lock.assert_called_once_with()

    def test_hardware_waits_for_new_idle_after_native_unlock(self):
        self.poll_at(1600)
        self.poll_at(1601, self.docked)
        self.poll_at(1602, self.undocked, locked=True)
        self.poll_at(1700)
        self.poll_at(1999)
        self.assertEqual(self.samples.call_count, 2)
        self.poll_at(2299)
        self.poll_at(2300, self.undocked)
        self.poll_at(2301, self.undocked)
        self.lock.assert_not_called()

    def test_lock_seen_only_by_slow_worker_restarts_idle(self):
        self.poll_at(1600)
        self.poll_at(1601, self.docked)
        self.poll_at(1607, replace(self.undocked, screen_locked=True))
        self.poll_at(1608)  # First live unlocked check after the worker's lock observation.
        self.poll_at(1907)
        self.assertEqual(self.samples.call_count, 2)
        self.poll_at(2207)
        self.poll_at(2208, self.undocked)
        self.poll_at(2209, self.undocked)
        self.lock.assert_not_called()

    def hold_at_threshold(self):
        self.poll_at(1599)
        self.poll_at(1600, self.open_on_ac)

    def test_idle_to_hold_to_dark_to_touch(self):
        api = self.hold_apis().return_value
        api.attach_mock(self.lock, "lock_screen")
        self.idle = tamper_lock.PhysicalIdle(
            dry_run=False, settings=tamper_lock.Settings(idle_seconds=24)
        )
        with self.assertLogs(level="INFO") as log:
            self.poll_at(1012)
            self.poll_at(1013, self.open_on_ac)
            self.assertEqual(api.IOPMAssertionCreateWithName.call_args.args[:3], (1, 255, 2))
            api.CFStringCreateWithCString.assert_any_call(
                None, b"PreventUserIdleDisplaySleep", 0x08000100
            )
            self.poll_at(
                1016, self.open_on_ac
            )  # A slow read is discarded without releasing the hold.
            api.IOPMAssertionRelease.assert_not_called()
            for now in range(1017, 1024):
                self.poll_at(now, self.open_on_ac)
            api.DisplayServicesSetBrightness.assert_not_called()
            self.poll_at(1024, self.open_on_ac)
            self.poll_at(1025, self.open_on_ac)
            self.input_at(1026)
            api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
            api.IOPMAssertionRelease.assert_not_called()
            self.poll_at(1026)
        self.assertEqual(
            [c for c in api.method_calls if not c[0].startswith("CG")][-3:],
            [
                call.lock_screen(),
                call.DisplayServicesSetBrightness(8, 0.625),
                call.IOPMAssertionRelease(42),
            ],
        )
        self.assertEqual(len(log.output), 3)  # Start, lock, end.

    def test_hold_leaves_an_already_dark_open_panel_alone(self):
        api = self.hold_apis().return_value
        api.DisplayServicesGetBrightness.side_effect = (
            None  # Leave the zero-initialized output alone.
        )
        api.DisplayServicesGetBrightness.return_value = 0
        self.hold_at_threshold()
        self.poll_at(1601, self.open_on_ac)
        self.input_at(1602)
        self.poll_at(1602)
        api.DisplayServicesSetBrightness.assert_not_called()
        self.assertEqual(api.DisplayServicesGetBrightness.call_count, 2)
        api.IOPMAssertionRelease.assert_called_once_with(42)

    def test_unplugging_while_dark_locks_before_next_poll_restores_brightness(self):
        api = self.hold_apis().return_value
        api.attach_mock(self.lock, "lock_screen")
        self.hold_at_threshold()
        self.poll_at(1610, self.open_on_ac)  # Too stale to renew the hold.
        self.poll_at(
            1611, replace(self.open_on_ac, ac_connected=False)
        )  # The hold would also expire this poll.
        self.lock.assert_called_once_with()
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
        api.IOPMAssertionRelease.assert_not_called()
        self.poll_at(1612)
        self.assertEqual(
            [c for c in api.method_calls if not c[0].startswith("CG")][-3:],
            [
                call.lock_screen(),
                call.DisplayServicesSetBrightness(8, 0.625),
                call.IOPMAssertionRelease(42),
            ],
        )

    def test_video_or_failed_read_defers_dimming_but_agent_assertions_do_not(self):
        api = self.hold_apis().return_value
        agents = b"\n".join(
            b'pid 123(agent): NoDisplaySleepAssertion named: "%s"' % name
            for name in (
                b"Capturing",
                b"MindRoom Desktop Control",
                b"Codex Computer Use interaction",
                b"caffeinate command-line tool",
            )
        )
        video = b'pid 85430(Spotify): [0x0003e0a600058a11] 00:11:57 NoDisplaySleepAssertion named: "Video Wake Lock"'

        def video_at_threshold(*_args, **_kwargs):
            self.samples.assert_called_with(1600)
            self.idle.sample.start.assert_called_once_with()
            return agents + b"\n" + video

        self.pmset.side_effect = video_at_threshold
        self.poll_at(1598)
        self.poll_at(1599, self.open_on_ac)
        self.pmset.assert_not_called()
        self.poll_at(1600, self.open_on_ac)
        api.DisplayServicesSetBrightness.assert_not_called()
        api.IOPMAssertionCreateWithName.assert_called_once()
        api.IOPMAssertionRelease.assert_not_called()

        for now, failure in enumerate(
            (
                OSError(),
                subprocess.TimeoutExpired("pmset", 1),
                subprocess.CalledProcessError(1, "pmset"),
            ),
            start=1601,
        ):
            self.pmset.side_effect = failure
            self.poll_at(now, self.open_on_ac)
            api.DisplayServicesSetBrightness.assert_not_called()
        self.pmset.side_effect = None
        self.pmset.return_value = agents
        self.poll_at(1604, self.open_on_ac)
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
        self.pmset.return_value += b"\n" + video
        self.poll_at(1605, self.open_on_ac)
        self.assertEqual(
            self.pmset.call_args_list,
            [
                call(
                    ["/usr/bin/pmset", "-g", "assertions"], stderr=subprocess.DEVNULL, timeout=0.5
                ),
            ]
            * 5,
        )
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
        self.input_at(1606)
        self.lock.assert_called_once_with()
        self.poll_at(1606)
        api.DisplayServicesSetBrightness.assert_called_with(8, 0.625)

    def test_hold_expires_after_ten_seconds_without_confirmation(self):
        api = self.hold_apis().return_value
        for change in (
            {"ac_connected": False},
            {"lid_closed": True},
            {"external_displays": frozenset({101})},
            {"external_displays": None},
            {"screen_locked": None},
            {"screen_locked": True},
        ):
            with self.subTest(change=change):
                api.reset_mock()
                self.clock.return_value = 1000
                self.idle = tamper_lock.PhysicalIdle(dry_run=False)
                locked = change.get("screen_locked", False)
                if locked is True:
                    self.hold_at_threshold()
                    self.poll_at(1601, locked=True)
                else:
                    self.poll_at(1598)
                    self.poll_at(1599, self.open_on_ac)
                    # Change before the lock threshold so only the hold's timeout is in play.
                    sample = (
                        self.open_on_ac if locked is None else replace(self.open_on_ac, **change)
                    )
                    self.poll_at(1599.5, sample, locked=locked)
                    self.poll_at(1600, locked=locked)
                    self.poll_at(1609, locked=locked)
                    api.IOPMAssertionRelease.assert_not_called()
                    self.poll_at(1610, self.open_on_ac if locked is False else None, locked=locked)
                api.DisplayServicesSetBrightness.assert_called_with(8, 0.625)
                api.IOPMAssertionRelease.assert_called_once_with(42)

    def test_early_hardware_change_updates_baseline_without_locking_or_resetting_idle(self):
        self.poll_at(1596)
        self.poll_at(1597, self.docked)
        self.poll_at(1598, self.undocked)
        self.lock.assert_not_called()
        self.assertEqual(self.idle.hardware, self.undocked)
        self.assertEqual(self.idle.last_input, 1000)
        self.poll_at(1599, self.docked)
        self.poll_at(1600, self.docked)
        self.poll_at(1601, self.undocked)
        self.lock.assert_called_once_with()

    def test_hold_api_failure_warns_once_and_does_not_disable_lock(self):
        api = self.hold_apis().return_value
        api.IOPMAssertionCreateWithName.side_effect = None
        api.IOPMAssertionCreateWithName.return_value = -1
        with self.assertLogs(level="WARNING") as log:
            self.hold_at_threshold()
            self.poll_at(1601, self.open_on_ac)
            self.input_at(1602)
        self.assertEqual(len(log.output), 1)
        api.IOPMAssertionCreateWithName.assert_called_once()
        api.DisplayServicesSetBrightness.assert_not_called()
        self.lock.assert_called_once_with()

    def test_brightness_failure_releases_assertion(self):
        api = self.hold_apis().return_value
        api.DisplayServicesGetBrightness.__name__ = "DisplayServicesGetBrightness"
        api.DisplayServicesGetBrightness.side_effect = None
        api.DisplayServicesGetBrightness.return_value = -1
        with self.assertLogs(level="WARNING") as log:
            self.hold_at_threshold()
            self.poll_at(1601, self.open_on_ac)
        self.assertEqual(len(log.output), 1)
        api.DisplayServicesSetBrightness.assert_not_called()
        api.IOPMAssertionRelease.assert_called_once_with(42)

    def test_dry_run_hold_calls_neither_api(self):
        cdll = self.hold_apis()
        self.idle = tamper_lock.PhysicalIdle(dry_run=True)
        with self.assertLogs(level="INFO") as log:
            self.hold_at_threshold()
            self.input_at(1601)
            self.poll_at(1601)
        self.assertEqual(
            [line.split(":root:")[1] for line in log.output],
            [
                "Would hold off auto-lock",
                "Would lock: physical input resumed after idle",
                "Would end auto-lock hold",
            ],
        )
        cdll.assert_not_called()
        self.lock.assert_not_called()

    def test_builtin_missing_from_one_display_list_is_dimmed_on_the_next_poll(self):
        api = self.hold_apis().return_value
        online = api.CGGetOnlineDisplayList.side_effect
        api.CGGetOnlineDisplayList.side_effect = None
        api.CGGetOnlineDisplayList.return_value = -1
        self.hold_at_threshold()
        api.DisplayServicesSetBrightness.assert_not_called()
        api.CGGetOnlineDisplayList.side_effect = online
        self.poll_at(1601, self.open_on_ac)
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)


class LockTests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    @patch("subprocess.run")
    @patch("ctypes.CDLL")
    def test_lock_uses_login_framework(self, cdll, run):
        tamper_lock._lock_screen()
        cdll.return_value.SACLockScreenImmediate.assert_called_once_with()
        run.assert_not_called()

    @patch("subprocess.run")
    @patch("ctypes.CDLL", side_effect=OSError("login framework unavailable"))
    def test_fallback_to_display_sleep(self, _cdll, run):
        with self.assertLogs(level="WARNING"):
            tamper_lock._lock_screen()
        run.assert_called_once_with(["/usr/bin/pmset", "displaysleepnow"], check=True, timeout=5)
