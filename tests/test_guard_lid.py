"""Exercise lid and power transitions while guarding the session."""

import unittest
from dataclasses import replace
from unittest.mock import call

from guard_fixtures import AC_ASSERTION, AC_ASSERTION_TYPE, LidFixture, online_displays

from tamper_lock import guard as tamper_lock


class LidTests(LidFixture, unittest.TestCase):
    def test_closed_undocked_guard_registers_an_ac_system_assertion(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        create = api.IOPMAssertionCreateWithName

        def types():
            return [entry.args[0] for entry in create.call_args_list]

        api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.poll_at(1000, locked=True)  # Battery-only startup.
        api.IOPSGetTimeRemainingEstimate.return_value = -2.0
        api.CFBooleanGetValue.return_value = False
        self.poll_at(1001, locked=True)
        api.CFBooleanGetValue.return_value = True
        api.CGDisplayIsBuiltin.return_value = False
        self.poll_at(1002, locked=True)
        api.CGDisplayIsBuiltin.return_value = True
        api.CFGetTypeID.return_value = 0  # Unknown lid state.
        self.poll_at(1003, locked=True)
        api.CFGetTypeID.return_value = 21
        online = api.CGGetOnlineDisplayList.side_effect
        api.CGGetOnlineDisplayList.side_effect = lambda *_: -1
        self.poll_at(1004, locked=True)  # A failed display read is not proof of undocking.
        api.CGGetOnlineDisplayList.side_effect = online
        api.IOServiceGetMatchingServices.return_value = -1
        self.poll_at(1005, locked=True)  # Neither is a failed IORegistry query.
        self.assertNotIn(AC_ASSERTION_TYPE, types())
        api.IOServiceGetMatchingServices.return_value = 0
        self.poll_at(1006, locked=True)
        self.assertEqual(
            create.call_args.args[:3], (AC_ASSERTION_TYPE, 255, b"Closed lid AC recovery")
        )

        api.CGDisplayIsBuiltin.return_value = False
        self.poll_at(1007, locked=True)
        api.IOPMAssertionRelease.assert_any_call(AC_ASSERTION)
        self.poll_at(1008, locked=True)
        self.assertEqual(types().count(AC_ASSERTION_TYPE), 1)

    def test_dark_attached_panel_excludes_the_ac_hold_even_when_not_online(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        api.CGGetOnlineDisplayList.side_effect = online_displays()
        api.IOIteratorNext.side_effect = [101, 102, 0]
        api.IORegistryEntryCreateCFProperty.side_effect = lambda service, key, *_: (
            {101: b"Embedded", 102: b"External"}[service] if key == b"Location" else 21
        )
        api.CFEqual.side_effect = lambda left, right: left == right

        self.poll_at(1000, locked=True)
        self.assertEqual(
            [entry.args[0] for entry in api.IOPMAssertionCreateWithName.call_args_list],
            [b"PreventUserIdleDisplaySleep"],
        )
        api.IOIteratorNext.side_effect = [101, 0]  # Only the embedded panel is attached.
        self.poll_at(1001, locked=True)
        self.assertEqual(api.IOPMAssertionCreateWithName.call_args.args[0], AC_ASSERTION_TYPE)

        api.IOIteratorNext.side_effect = [101, 102, 0]
        self.poll_at(1002, locked=True)
        api.IOPMAssertionRelease.assert_called_once_with(AC_ASSERTION)

    def test_system_assertion_refusal_does_not_interrupt_lid_or_display_control(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        create = api.IOPMAssertionCreateWithName.side_effect
        api.IOPMAssertionCreateWithName.side_effect = lambda kind, *args: (
            -1 if kind == AC_ASSERTION_TYPE else create(kind, *args)
        )
        with self.assertLogs(level="WARNING") as log:
            self.poll_at(1000)
            self.poll_at(1001)
        self.assertEqual(len(log.output), 1)
        self.assertIn("AC system sleep hold unavailable", log.output[0])
        self.assertEqual(api.IOPMAssertionCreateWithName.call_count, 2)
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
        self.assertTrue(self.idle.lid.awake)

    def test_failed_system_release_is_retried_in_later_polls_without_spam(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        self.poll_at(1000)
        api.CFBooleanGetValue.return_value = False
        api.IOPMAssertionRelease.side_effect = (-1, 0, -1, 0)
        with self.assertLogs(level="WARNING") as log:
            self.poll_at(1001)
            self.poll_at(1002, locked=True)
            self.assertEqual(
                api.IOPMAssertionRelease.call_args_list, [call(AC_ASSERTION), call(42)]
            )
            self.poll_at(1011, locked=True)
            self.poll_at(1021, locked=True)
            self.poll_at(1031, locked=True)
        self.assertEqual(len(log.output), 1)
        self.assertEqual(
            api.IOPMAssertionRelease.call_args_list,
            [call(AC_ASSERTION), call(42), call(AC_ASSERTION), call(AC_ASSERTION)],
        )

    def test_zero_or_short_grace_locks_before_sleep(self):
        api = self.hold_apis().return_value
        api.attach_mock(self.lock, "lock_screen")
        for grace in (0, 5):
            with self.subTest(grace=grace):
                api.reset_mock()
                self.clock.return_value = 1000
                self.idle = tamper_lock.PhysicalIdle(
                    dry_run=False, settings=tamper_lock.Settings(battery_grace_seconds=grace)
                )
                self.real_mock_lid(api)
                self.poll_at(1000)
                api.IOPSGetTimeRemainingEstimate.return_value = 60.0
                if grace:
                    self.poll_at(1001)
                    self.poll_at(1005)
                    self.lock.assert_not_called()
                self.poll_at(1001 + grace)
                self.lock.assert_called_once_with()
                last = [
                    c
                    for c in api.mock_calls
                    if c[0] in ("lock_screen", "IOConnectCallScalarMethod")
                ]
                self.assertEqual(last[-2], call.lock_screen())
                self.assertEqual(last[-1].args[2][0], 0)

    def test_ac_sweep_sees_bump_before_powerd_without_locking(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        self.poll_at(1599)
        self.poll_at(1600, self.undocked)
        self.poll_at(
            1601, replace(self.undocked, ac_connected=False)
        )  # Only the sweep sees the loss.
        self.lock.assert_not_called()
        api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.poll_at(
            1602, self.undocked
        )  # The next sweep sees AC back while powerd still reports battery.
        self.assertEqual(self.idle.hardware, self.undocked)
        api.IOPSGetTimeRemainingEstimate.return_value = -2.0
        self.poll_at(1603)
        self.lock.assert_not_called()
        api.IOPMAssertionRelease.assert_not_called()
        self.assertTrue(self.idle.lid.awake)

    def test_keyboard_attachment_during_battery_grace_locks_after_idle(self):
        api = self.hold_apis().return_value
        self.real_mock_lid(api)
        powered = replace(self.undocked, external_inputs=frozenset())
        battery = replace(powered, ac_connected=False)
        self.poll_at(1599)
        self.poll_at(1600, powered)
        api.IOPSGetTimeRemainingEstimate.return_value = 60.0
        self.poll_at(1601, battery)
        self.lock.assert_not_called()
        with self.assertLogs(level="INFO") as log:
            self.poll_at(1602, replace(battery, external_inputs=frozenset({102})))
        self.assertIn("INFO:root:Locking: external keyboard or mouse attached", log.output)
        self.lock.assert_called_once_with()
        api.IOPMAssertionRelease.assert_not_called()
        self.assertTrue(self.idle.lid.awake)

    def test_open_restores_locked_or_already_dark_panel(self):
        api = self.hold_apis().return_value
        for locked, dark in ((True, False), (True, True), (False, True)):
            with self.subTest(locked=locked, already_dark=dark):
                api.reset_mock()
                self.lock.reset_mock()
                self.idle = tamper_lock.PhysicalIdle(dry_run=False)
                self.real_mock_lid(api)
                if dark:
                    api.DisplayServicesGetBrightness.side_effect = (
                        None  # Leave the zero-initialized output alone.
                    )
                    api.DisplayServicesGetBrightness.return_value = 0
                self.poll_at(1000, locked=locked)
                self.assertEqual(api.IOPMAssertionCreateWithName.call_count, 2)
                expected = [] if dark else [call(8, 0.0)]
                self.assertEqual(api.DisplayServicesSetBrightness.call_args_list, expected)
                api.CFBooleanGetValue.return_value = False
                self.poll_at(1001, locked=locked)
                self.poll_at(1002, locked=True)
                self.assertEqual(
                    api.DisplayServicesSetBrightness.call_args_list,
                    expected + [call(8, 0.5 if dark else 0.625)],
                )
                self.assertEqual(
                    api.IOPMAssertionRelease.call_args_list, [call(AC_ASSERTION), call(42)]
                )
                self.assertEqual(self.lock.call_count, int(not locked))

    def test_closed_undocked_battery_grace(self):
        api = self.hold_apis().return_value
        api.attach_mock(self.lock, "lock_screen")
        lock, dim = call.lock_screen(), call.DisplayServicesSetBrightness(8, 0.0)
        release_ac = call.IOPMAssertionRelease(AC_ASSERTION)
        restore, release = (
            call.DisplayServicesSetBrightness(8, 0.625),
            call.IOPMAssertionRelease(42),
        )
        battery = replace(self.undocked, ac_connected=False)
        for ending, lock_timing in (
            ("reconnect", None),
            ("expires", None),
            ("expires", "before disconnect"),
            ("expires", "during grace"),
            ("open", None),
        ):
            with self.subTest(ending=ending, lock_timing=lock_timing):
                locked = lock_timing is not None
                locked_before_disconnect = lock_timing == "before disconnect"
                api.reset_mock()
                self.clock.return_value = 1000
                self.idle = tamper_lock.PhysicalIdle(dry_run=False)
                self.real_mock_lid(api)

                def set_awake(_connection, _method, args, *_):
                    if not args[0]:
                        self.assertEqual(self.lock.call_count, int(not locked))
                        if ending != "open":
                            api.IOPMAssertionRelease.assert_called_once_with(42)
                    return 0

                api.IOConnectCallScalarMethod.side_effect = set_awake
                self.poll_at(1599)
                self.poll_at(1600, self.undocked)
                if locked_before_disconnect:
                    self.poll_at(1600.5, locked=True)
                api.IOPSGetTimeRemainingEstimate.return_value = 60.0
                self.poll_at(1601, battery, locked=locked_before_disconnect)
                self.poll_at(
                    1621, locked=locked
                )  # Past the usual 10 s timeout for an unconfirmed hold.
                self.poll_at(1720, locked=locked)
                self.lock.assert_not_called()
                api.IOPMAssertionRelease.assert_not_called()
                api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
                self.assertEqual(api.IOPMAssertionCreateWithName.call_count, 2)
                self.assertTrue(self.idle.lid.awake)
                if ending == "reconnect":
                    api.IOPSGetTimeRemainingEstimate.return_value = -2.0
                    self.poll_at(1720.5)
                    api.IOPSGetTimeRemainingEstimate.return_value = 60.0
                    self.poll_at(1721)  # A second outage gets its own full grace.
                    self.poll_at(1840)
                    self.lock.assert_not_called()
                    api.IOPMAssertionRelease.assert_not_called()
                    self.poll_at(1841)
                elif ending == "open":
                    api.CFBooleanGetValue.return_value = False
                    self.poll_at(1720.5, allow_hold=False)
                    self.lock.assert_called_once_with()
                    self.poll_at(1721, locked=True, allow_hold=False)
                else:
                    self.poll_at(1721, locked=locked)
                self.assertFalse(self.idle.lid.awake)
                self.assertEqual(
                    [c for c in api.mock_calls if c in (lock, dim, restore, release, release_ac)],
                    [
                        dim,
                        *([] if locked else [lock]),
                        *([release_ac] if ending == "open" else []),
                        restore,
                        release,
                    ],
                )
                if ending != "open":
                    self.poll_at(1850, locked=True)
                    api.IOPSGetTimeRemainingEstimate.return_value = -2.0
                    self.poll_at(2000, locked=True)
                    self.poll_at(2001, locked=True)
                    self.assertTrue(self.idle.lid.awake)
                    self.assertEqual(api.IOPMAssertionCreateWithName.call_count, 3)
                    self.assertEqual(
                        api.IOPMAssertionCreateWithName.call_args.args[0],
                        b"PreventUserIdleDisplaySleep",
                    )
                    api.IOPMAssertionRelease.assert_called_once_with(42)

    def test_closed_docked_power_loss_allows_sleep_but_display_loss_on_ac_does_not(self):
        api = self.hold_apis().return_value
        api.attach_mock(self.lock, "lock_screen")
        for unplug in (True, False):
            with self.subTest(unplug=unplug):
                self.idle = tamper_lock.PhysicalIdle(dry_run=False)
                self.real_mock_lid(api)
                api.CGDisplayIsBuiltin.return_value = False
                self.poll_at(1000)
                api.reset_mock()
                api.IOPSGetTimeRemainingEstimate.return_value = 60.0 if unplug else -2.0
                api.CGDisplayIsBuiltin.return_value = not unplug
                self.poll_at(1001)
                self.assertEqual(
                    [
                        c[0]
                        for c in api.mock_calls
                        if c[0]
                        in (
                            "lock_screen",
                            "IOConnectCallScalarMethod",
                        )
                    ],
                    [*(["lock_screen"] if unplug else []), "IOConnectCallScalarMethod"],
                )
                self.assertIs(self.idle.lid.awake, not unplug)
