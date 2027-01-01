"""Exercise monitor startup, polling and cleanup through the run loop."""

import logging
import signal
import subprocess
import unittest
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, call, patch

from guard_fixtures import (
    AC_ASSERTION,
    AC_ASSERTION_TYPE,
    IdleFixture,
    MonitorFixture,
    manual_sample,
    mock_hold_apis,
    then_repeat,
)

from tamper_lock import ddc, hardware, monitor
from tamper_lock import guard as tamper_lock


class MonitorLifecycleTests(MonitorFixture, unittest.TestCase):
    def test_close_and_open_on_ac(self):
        mock_hold_apis(self.api)
        self.api.attach_mock(self.lock, "lock_screen")
        self.api.CFBooleanGetValue.side_effect = then_repeat(False, True, False)

        def on_open():
            self.lock.assert_called_once_with()
            self.api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
            return 3

        with patch("subprocess.check_output", return_value=b'named: "Video Wake Lock"') as pmset:
            self.stop_monitor(3, 3, on_open)
        self.assertEqual(self.lid_commands(), [(12, 1)] * 4)  # Also reasserts after a wake.
        self.assertEqual(
            [
                entry
                for entry in self.api.method_calls
                if entry[0]
                in (
                    "DisplayServicesSetBrightness",
                    "lock_screen",
                    "IOPMAssertionRelease",
                )
            ],
            [
                call.DisplayServicesSetBrightness(8, 0.0),
                call.lock_screen(),
                call.IOPMAssertionRelease(AC_ASSERTION),
                call.DisplayServicesSetBrightness(8, 0.625),
                call.IOPMAssertionRelease(42),
            ],
        )
        pmset.assert_not_called()

    def test_first_check_on_battery_clears_setting_once(self):
        self.api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.stop_monitor(3)
        self.assertEqual(self.lid_commands(), [(12, 0)])
        self.lock.assert_not_called()

    def test_restart_on_battery_with_lid_closed_locks_before_allowing_sleep(self):
        self.api.CFBooleanGetValue.return_value = (
            True  # A killed guard left the setting on, then AC was lost.
        )
        self.api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.lock.side_effect = lambda: self.assertEqual(self.lid_commands(), [])
        self.stop_monitor(3)
        self.assertEqual(self.lid_commands(), [(12, 0)])
        self.lock.assert_called_once_with()

    def test_unreadable_console_uses_the_last_known_lock_state(self):
        for last, change in ((False, "unplug"), (False, "open"), (True, "unplug"), (True, "open")):
            with self.subTest(last=last, change=change):
                self.lock.reset_mock()
                self.console.side_effect = then_repeat(last, None)
                self.api.CFBooleanGetValue.side_effect = then_repeat(True, change == "unplug")
                self.api.IOPSGetTimeRemainingEstimate.side_effect = then_repeat(
                    -2.0, 60.0 if change == "unplug" else -2.0
                )
                self.stop_monitor(3)
                self.assertEqual(self.lock.call_count, int(not last))

    def test_sigterm_and_restart_while_closed_on_ac_and_battery(self):
        mock_hold_apis(self.api)
        self.api.CFBooleanGetValue.return_value = True
        self.api.attach_mock(self.lock, "lock_screen")
        for on_ac in (True, True, False):  # The second run restarts while still closed on AC.
            self.api.reset_mock()
            self.api.IOPSGetTimeRemainingEstimate.return_value = -2.0

            def unplug():
                self.api.IOPSGetTimeRemainingEstimate.return_value = 60.0
                self.clock.return_value += 1
                return 3

            def sigterm():
                self.lock.assert_not_called()  # In particular, no lock on entering the grace period.
                signal.raise_signal(signal.SIGTERM)
                return 3

            with self.assertRaises(SystemExit):
                self.stop_monitor(*(sigterm,) if on_ac else (unplug, sigterm))
            self.assertEqual(
                self.lid_commands(), [(12, 1)] * (1 if on_ac else 2) + ([] if on_ac else [(12, 0)])
            )
            self.assertEqual(
                [
                    c
                    for c in self.api.mock_calls
                    if c[0]
                    in (
                        "DisplayServicesSetBrightness",
                        "lock_screen",
                        "IOPMAssertionRelease",
                    )
                ],
                [
                    call.DisplayServicesSetBrightness(8, 0.0),
                    *([] if on_ac else [call.lock_screen()]),
                    call.DisplayServicesSetBrightness(8, 0.625),
                    call.IOPMAssertionRelease(42),
                    call.IOPMAssertionRelease(AC_ASSERTION),
                ],
            )

    def test_terminal_interrupt_or_uninstall_locks_before_restoring_displays_on_ac(self):
        mock_hold_apis(self.api)
        self.api.CFBooleanGetValue.return_value = True
        self.api.attach_mock(self.lock, "lock_screen")
        for managed in (False, True):
            with self.subTest(managed=managed):
                self.api.reset_mock()
                uninstalling = False
                requested = Mock(side_effect=lambda: uninstalling)

                def interrupt(*_args):
                    nonlocal uninstalling
                    requested.assert_not_called()
                    uninstalling = managed
                    ddc._DDC_LOCK.write_bytes(b"\0")
                    signal.raise_signal(signal.SIGTERM if managed else signal.SIGINT)
                    return 3

                def complete_wake(*, timeout):
                    self.assertEqual(self.lid_commands(), [(12, 1), (12, 0)])
                    self.assertEqual(
                        self.api.IOPMAssertionRelease.call_args_list,
                        [call(42), call(AC_ASSERTION)],
                    )
                    self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0\0")
                    ddc._DDC_LOCK.write_bytes(b"")

                self.api.CFRunLoopRunInMode.side_effect = interrupt
                with (
                    patch.object(ddc, "complete_wake", side_effect=complete_wake) as wake,
                    self.assertRaises(SystemExit) if managed else nullcontext(),
                ):
                    self.assertEqual(
                        monitor.run_physical_idle(
                            tamper_lock.PhysicalIdle(dry_run=False),
                            managed=managed,
                            uninstall_requested=requested,
                        ),
                        0,
                    )
                if managed:
                    requested.assert_called_once_with()
                    wake.assert_not_called()  # The uninstaller owns the pending wake.
                    self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0\0")
                else:
                    requested.assert_not_called()
                    wake.assert_called_once_with(timeout=None)
                self.assertEqual(self.lid_commands(), [(12, 1), (12, 0)])
                self.assertEqual(
                    self.api.IOPMAssertionRelease.call_args_list, [call(42), call(AC_ASSERTION)]
                )
                names = ("lock_screen", "DisplayServicesSetBrightness", "IOConnectCallScalarMethod")
                self.assertEqual(
                    [c[0] for c in self.api.mock_calls if c[0] in names],
                    [names[1], names[2], names[0], names[1], names[2]],
                )

    def test_terminal_hangup_restores_lid_sleep_on_ac(self):
        # Ignore SIGHUP outside the guard so a regression cannot kill the test runner.
        self.addCleanup(signal.signal, signal.SIGHUP, signal.signal(signal.SIGHUP, signal.SIG_IGN))

        def hangup(*_args):
            signal.raise_signal(signal.SIGHUP)
            return 1

        self.api.CFRunLoopRunInMode.side_effect = hangup
        self.assertEqual(
            monitor.run_physical_idle(tamper_lock.PhysicalIdle(dry_run=False), managed=False), 0
        )
        self.assertEqual(self.lid_commands(), [(12, 1), (12, 0)])
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_managed_observer_relinquishes_when_console_user_changes(self):
        def handoff():
            self.active_console.return_value = False
            return 3

        self.assertIn("relinquishing the live guard", self.stop_monitor(handoff, dry_run=True))
        self.api.IOServiceOpen.assert_not_called()
        self.api.CFRunLoopRunInMode.assert_called_once()

    def test_managed_guard_restores_lid_sleep_on_console_handoff_without_locking_new_user(self):
        mock_hold_apis(self.api)
        self.api.CFBooleanGetValue.return_value = True

        def switch_console_during_read():
            self.active_console.return_value = False
            return True  # This lock observation belongs to the new user.

        def next_poll():
            ddc._DDC_LOCK.write_bytes(b"\0")
            self.console.side_effect = switch_console_during_read
            return 3

        with patch.object(ddc, "complete_wake") as wake:
            self.stop_monitor(next_poll)
        wake.assert_not_called()
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0")
        self.api.ddc.assert_not_called()
        self.assertEqual(self.lid_commands(), [(12, 1), (12, 0)])
        self.lock.assert_not_called()
        self.api.DisplayServicesSetBrightness.assert_called_with(8, 0.625)
        self.assertCountEqual(
            self.api.IOPMAssertionRelease.call_args_list, [call(42), call(AC_ASSERTION)]
        )

    def test_uninstall_stop_locks_unknown_laptop_but_not_confirmed_desktop(self):
        self.api.IORegistryEntryCreateCFProperty.return_value = None
        for desktop, expected in ((True, []), (False, [call.lock_screen(), call.allow_sleep()])):
            with self.subTest(desktop=desktop):
                order = Mock()
                self.lock.side_effect = order.lock_screen

                def allow_sleep(*_args):
                    order.allow_sleep()
                    return 0

                self.api.IOConnectCallScalarMethod.side_effect = allow_sleep

                def interrupt(*_args):
                    order.reset_mock()
                    signal.raise_signal(signal.SIGTERM)
                    return 3

                self.api.CFRunLoopRunInMode.side_effect = interrupt
                with (
                    patch.object(hardware, "_is_desktop", return_value=desktop),
                    self.assertRaises(SystemExit),
                ):
                    monitor.run_physical_idle(
                        tamper_lock.PhysicalIdle(dry_run=False),
                        managed=True,
                        uninstall_requested=lambda: True,
                    )
                self.assertEqual(order.mock_calls, expected)

    def test_restart_locks_before_waking_a_dark_dell_on_the_next_poll(self):
        self.api.attach_mock(self.lock, "lock_screen")
        self.api.CGDisplayIsBuiltin.return_value = False
        wake, lock = call.ddc("wake"), call.lock_screen()
        for owed, console, expected in (
            (b"\0", False, [lock, wake]),  # The Dell went dark under a killed guard.
            (b"\0", None, [lock, wake]),
            (b"\0", True, [wake]),
            (
                b"\0\0",
                False,
                [wake],
            ),  # Locked since, so an unlocked session belongs to a returned user.
        ):
            with self.subTest(owed=owed, console=console):
                self.api.reset_mock()
                self.console.return_value = console
                ddc._DDC_LOCK.write_bytes(owed)
                self.stop_monitor(3)
                self.assertEqual([c for c in self.api.mock_calls if c in (lock, wake)], expected)

    def stop_with_pending_wake(self):
        self.api.CGDisplayIsBuiltin.return_value = False
        self.api.CFBooleanGetValue.return_value = True

        def stop_while_dark(*_args):
            ddc._DDC_LOCK.write_bytes(b"\0")
            signal.raise_signal(signal.SIGTERM)
            return 3

        self.api.CFRunLoopRunInMode.side_effect = stop_while_dark
        with self.assertRaises(SystemExit):
            self.run_monitor()

    def test_managed_sigterm_locks_then_completes_wake_without_a_replacement(self):
        self.api.attach_mock(self.lock, "lock_screen")

        def complete_wake(*_args, **_kwargs):
            self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0\0")
            self.api.ddc("wake")
            ddc._DDC_LOCK.write_bytes(b"")

        with patch.object(ddc, "complete_wake", side_effect=complete_wake):
            self.stop_with_pending_wake()
        wake, lock = call.ddc("wake"), call.lock_screen()
        self.assertEqual([c for c in self.api.mock_calls if c in (lock, wake)], [lock, wake])
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"")

    def test_managed_sigterm_times_out_and_reaps_wake_before_replacement_retries(self):
        child = Mock(**{"poll.return_value": None})
        child.wait.side_effect = (subprocess.TimeoutExpired("wake", 4), -signal.SIGKILL)
        with (
            patch.object(ddc, "launch_ddc", return_value=child) as launch,
            patch.object(logging, "warning") as warn,
        ):
            self.stop_with_pending_wake()
        launch.assert_called_once_with("wake")
        self.assertEqual(
            child.method_calls,
            [call.wait(timeout=4), call.poll(), call.kill(), call.wait(timeout=2)],
        )
        warn.assert_called_once()
        self.assertIn("wake", str(warn.call_args).lower())
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0\0")
        self.assertEqual(self.lid_commands(), [(12, 1)])  # Leave the AC override set.

        self.stop_monitor(3)
        self.api.ddc.assert_called_once_with("wake")
        self.lock.assert_called_once_with()
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"")

    def test_docked_return_to_ac_prevents_lid_sleep(self):
        self.api.CGDisplayIsBuiltin.return_value = False
        self.api.CFBooleanGetValue.side_effect = then_repeat(False, True)
        self.api.IOPSGetTimeRemainingEstimate.side_effect = then_repeat(60.0, -2.0)

        def sigterm():
            signal.raise_signal(signal.SIGTERM)
            return 3

        with self.assertRaises(SystemExit):
            self.stop_monitor(3, sigterm)
        self.assertEqual(
            self.lid_commands(), [(12, 0), (12, 1)]
        )  # powerd does not know that we cleared it.
        self.lock.assert_not_called()

    def test_failed_lid_refresh_exits_without_clearing_override_on_ac(self):
        self.api.CFBooleanGetValue.return_value = True
        self.api.CGDisplayIsBuiltin.return_value = False
        self.api.IOConnectCallScalarMethod.side_effect = (0, -1, 0)
        self.assertIn("IOConnectCallScalarMethod failed", self.stop_monitor(3, 3))
        self.api.CFRunLoopRunInMode.assert_called_once()
        self.assertEqual(self.lid_commands(), [(12, 1)] * 2)
        self.lock.assert_not_called()

    def test_failed_first_lid_refresh_still_attempts_pending_wake(self):
        self.api.CGDisplayIsBuiltin.return_value = False
        self.api.IOConnectCallScalarMethod.return_value = -1
        ddc._DDC_LOCK.write_bytes(b"\0")

        def complete_wake(*, timeout):
            self.lock.assert_called_once_with()
            self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0\0")
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
            ddc._DDC_LOCK.write_bytes(b"")

        with patch.object(ddc, "complete_wake", side_effect=complete_wake) as wake:
            log = self.stop_monitor()
        self.assertIn("IOConnectCallScalarMethod failed (-0x1)", log)
        self.api.CFRunLoopRunInMode.assert_not_called()
        self.assertEqual(self.lid_commands(), [(12, 1)])  # No attempt to clear the AC override.
        self.api.ddc.assert_not_called()  # The ordinary DDC poll was never reached.
        wake.assert_called_once()
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"")

    def test_quick_close_and_open_on_battery_does_not_lock(self):
        self.api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.api.CFBooleanGetValue.side_effect = then_repeat(False, True, False)
        self.stop_monitor(3, 3)
        self.lock.assert_not_called()

    def check_hardware_flow(self, initial, *steps):
        def advance(now, state, locks, returning=None):
            nonlocal current
            self.assertEqual(self.lock.call_count, locks, f"before check at {now}")
            if returning is not None:
                pending.state = returning
            current = state
            self.clock.return_value = now
            self.console.return_value = state.screen_locked
            self.api.CFBooleanGetValue.return_value = state.lid_closed
            self.api.CGDisplayIsBuiltin.return_value = not state.external_displays
            self.api.IOPSGetTimeRemainingEstimate.return_value = (
                -2.0 if state.ac_connected else 60.0
            )
            return 3

        def completed(started):
            nonlocal pending
            pending = manual_sample(started, current)
            return pending

        current, pending = initial, None
        advance(1000, initial, 0)
        mock_hold_apis(self.api)
        with (
            patch.object(tamper_lock, "_HardwareSample", side_effect=completed),
            patch(
                "subprocess.check_output",
                return_value=b"",
            ),
        ):
            return self.stop_monitor(*(lambda step=step: advance(*step) for step in steps))

    def test_idle_hardware_changes_lock_once(self):
        docked, undocked, opened = (
            IdleFixture.docked,
            IdleFixture.undocked,
            IdleFixture.open_on_ac,
        )
        for before, after, immediate, reason in (
            (docked, replace(docked, lid_closed=False), False, "lid opened"),
            (undocked, opened, True, "lid opened"),
            (opened, replace(opened, ac_connected=False), False, "AC power disconnected"),
        ):
            with self.subTest(before=before, immediate=immediate, reason=reason):
                self.api.reset_mock()
                self.lock.reset_mock()
                log = self.check_hardware_flow(
                    before,
                    (1598, before, 0),
                    (1599, before, 0),
                    (1600, after, 0, after if immediate else None),
                    (1601, after, int(immediate)),
                    (1602, after, 1),
                    (1603, after, 1),
                )
                self.assertIn(f"Locking: {reason}", log)
                self.lock.assert_called_once_with()
                if not after.ac_connected:
                    self.assertEqual(self.lid_commands(), [(12, 1)] * 3 + [(12, 0)])

    def test_open_after_authenticating_retires_pending_idle_sample(self):
        closed, opened = IdleFixture.undocked, IdleFixture.open_on_ac
        self.check_hardware_flow(
            closed,
            (1598, closed, 0),
            (1599, closed, 0),
            (1600, replace(closed, screen_locked=True), 0, opened),
            (1601, opened, 0),
            (1602, opened, 0),
        )
        self.lock.assert_not_called()

    def test_docked_with_recent_input_does_not_hold_or_lock_on_open(self):
        closed = IdleFixture.docked
        for displays in (closed.external_displays, frozenset()):
            with self.subTest(external_on_open=bool(displays)):
                self.api.reset_mock()
                self.check_hardware_flow(
                    closed, (1001, replace(closed, lid_closed=False, external_displays=displays), 0)
                )
                self.assertEqual(self.lid_commands(), [(12, 1)] * 2)
                self.api.IOPMAssertionCreateWithName.assert_not_called()
                self.lock.assert_not_called()

    def test_unreadable_lid_keeps_closed_state_until_the_hold_times_out(self):
        mock_hold_apis(self.api)
        self.api.IORegistryEntryCreateCFProperty.side_effect = then_repeat(7, 7, None, None, 7)
        self.api.CFBooleanGetValue.side_effect = then_repeat(True, False)

        def after_missing_read(now, releases):
            self.lock.assert_not_called()
            self.api.DisplayServicesSetBrightness.assert_any_call(8, 0.0)
            self.assertEqual(self.api.IOPMAssertionRelease.call_count, releases)
            self.clock.return_value = now
            return 3

        self.stop_monitor(
            3, lambda: after_missing_read(1011, 0), lambda: after_missing_read(1011, 1)
        )
        self.lock.assert_called_once_with()

    def test_loop_abort_on_battery_locks_before_releasing_hold_and_allowing_sleep(self):
        mock_hold_apis(self.api)
        self.api.attach_mock(self.lock, "lock_screen")
        self.api.CFBooleanGetValue.return_value = True
        self.api.IORegistryEntryCreateCFProperty.side_effect = then_repeat(7, 7, None)
        self.api.IOPSGetTimeRemainingEstimate.side_effect = then_repeat(-2.0, 60.0)
        self.assertIn("HID run loop stopped", self.stop_monitor(3))
        brightness, lid, lock, release = (
            "DisplayServicesSetBrightness",
            "IOConnectCallScalarMethod",
            "lock_screen",
            "IOPMAssertionRelease",
        )
        self.assertEqual(
            [c[0] for c in self.api.method_calls if c[0] in (brightness, lid, lock, release)],
            [brightness, lid, lid, lock, brightness, release, lid, release],
        )
        self.assertEqual(self.lid_commands(), [(12, 1), (12, 1), (12, 0)])
        self.assertEqual(
            self.api.IOPMAssertionRelease.call_args_list, [call(42), call(AC_ASSERTION)]
        )

    def test_failed_lid_clear_is_retried_once_in_cleanup(self):
        self.api.IOPSGetTimeRemainingEstimate.side_effect = then_repeat(-2.0, 60.0)
        self.api.IOConnectCallScalarMethod.side_effect = (0, -1, 0)
        self.assertIn("IOConnectCallScalarMethod failed", self.stop_monitor(3))
        self.api.CFRunLoopRunInMode.assert_called_once()
        self.assertEqual(self.lid_commands(), [(12, 1), (12, 0), (12, 0)])

    def test_failed_closed_hold_does_not_clear_lid_override(self):
        self.api.CFBooleanGetValue.return_value = True
        mock_hold_apis(self.api)
        create = self.api.IOPMAssertionCreateWithName.side_effect
        self.api.IOPMAssertionCreateWithName.side_effect = lambda kind, *args: (
            create(kind, *args) if kind == AC_ASSERTION_TYPE else -1
        )
        self.api.CFRunLoopRunInMode.side_effect = (3, 3, KeyboardInterrupt)
        with self.assertLogs(level="WARNING") as log, self.assertRaises(KeyboardInterrupt):
            self.run_monitor()
        self.assertEqual(len(log.output), 1)
        self.assertEqual(self.lid_commands(), [(12, 1)] * 3)
        self.api.IOPMAssertionRelease.assert_called_once_with(AC_ASSERTION)

    def test_dry_run_only_logs_closed_hold_and_open_lock(self):
        self.api.CFBooleanGetValue.side_effect = then_repeat(True, False)
        log = self.stop_monitor(3, dry_run=True)
        self.assertIn("Would prevent lid sleep", log)
        self.assertIn("Would hold off auto-lock", log)
        self.assertIn("Would lock: lid opened", log)
        self.assertEqual(self.lid_commands(), [])
        self.api.IOServiceOpen.assert_not_called()
        self.api.IOPMAssertionCreateWithName.assert_not_called()
        self.api.DisplayServicesSetBrightness.assert_not_called()
        self.lock.assert_not_called()

    def test_sigterm_while_dark_cleans_up_and_exits_nonzero(self):
        mock_hold_apis(self.api)
        self.enterContext(patch("subprocess.check_output", return_value=b""))
        original = signal.getsignal(signal.SIGTERM)
        self.lock.side_effect = lambda: signal.raise_signal(signal.SIGTERM)

        def tick(_mode, seconds, _return_after_source):
            self.assertEqual(seconds, 1.0)
            self.clock.return_value = max(1599, self.clock.return_value + 1)
            if self.clock.return_value == 1601:
                self.api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
                self.assertTrue(callable(signal.getsignal(signal.SIGTERM)))
                self.emit(7)  # Deliver SIGTERM from inside the ctypes HID callback.
                self.api.IOPMAssertionRelease.assert_not_called()  # The handler only sets the flag.
            self.assertLessEqual(self.clock.return_value, 1601)
            return 3

        self.api.CFRunLoopRunInMode.side_effect = tick
        with (
            patch.object(tamper_lock, "_HardwareSample") as sample,
            self.assertRaises(SystemExit) as exit_,
        ):
            sample.return_value.configure_mock(
                state=IdleFixture.open_on_ac, outdated=False, started=1599
            )
            sample.return_value.is_alive.return_value = False
            self.run_monitor()
        self.assertNotEqual(exit_.exception.code, 0)
        self.assertIs(signal.getsignal(signal.SIGTERM), original)
        self.api.DisplayServicesSetBrightness.assert_called_with(8, 0.625)
        self.api.IOPMAssertionRelease.assert_called_once_with(42)
        self.assertEqual(self.lid_commands(), [(12, 1)] * 3)
