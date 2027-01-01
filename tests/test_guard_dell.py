"""Exercise the guard’s Dell probe, standby and wake coordination."""

import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, call, patch

from guard_fixtures import LidFixture, mock_panel, online_displays, then_repeat

from tamper_lock import ddc
from tamper_lock import guard as tamper_lock


class DellHoldTests(LidFixture, unittest.TestCase):
    def dock_with_ddc(self, *, opt_in=True):
        self.idle = tamper_lock.PhysicalIdle(
            dry_run=False, settings=tamper_lock.Settings(dell_standby=opt_in)
        )
        api = self.hold_apis().return_value
        self.launch_ddc = mock_panel(self, api)
        api.ddc_result.return_value = 0
        api.ddc_result.side_effect = None
        api.attach_mock(self.lock, "lock_screen")
        self.idle.lid = Mock(
            awake=True,
            **{
                "closed.return_value": True,
                "on_ac.return_value": True,
                "external_count.return_value": 1,
                "external_attached.return_value": False,  # No unlisted attachment if count is zero.
            },
        )
        return api

    def poll_docked(self, state=None):
        self.poll_at(1000)
        self.poll_at(1001)
        self.poll_at(1300)
        for now in (1301, 1598, 1599, 1600, 1601):
            self.poll_at(now, state or self.docked)

    def test_default_does_not_probe_but_recovers_outstanding_wake(self):
        api = self.dock_with_ddc(opt_in=False)
        self.poll_docked()
        api.ddc.assert_not_called()
        api.IOPMAssertionCreateWithName.assert_not_called()
        ddc._DDC_LOCK.write_bytes(b"\0")
        self.poll_at(1602, self.docked)
        self.assertEqual(
            [c for c in api.mock_calls if c in (call.lock_screen(), call.ddc("wake"))],
            [call.lock_screen(), call.ddc("wake")],
        )

    def test_dry_run_does_not_consume_pending_wake(self):
        api = self.dock_with_ddc()
        self.idle = tamper_lock.PhysicalIdle(
            dry_run=True, settings=tamper_lock.Settings(dell_standby=True)
        )
        ddc._DDC_LOCK.write_bytes(b"\0")
        self.poll_at(1000, locked=True)
        with patch.object(ddc, "launch_ddc") as wake:
            self.idle.stop(tamper_lock.StopMode.PERMANENT)
        wake.assert_not_called()
        self.assertEqual(ddc._DDC_LOCK.read_bytes(), b"\0")
        api.ddc.assert_not_called()
        self.lock.assert_not_called()

    def test_docked_closed_goes_dark_then_locks_before_retrying_wake(self):
        api = self.dock_with_ddc()
        self.poll_docked()
        api.IOPMAssertionCreateWithName.assert_called_once()
        self.assertEqual(api.ddc.call_args_list, [call("probe"), call("standby")])
        api.DisplayServicesSetBrightness.assert_not_called()
        api.reset_mock()
        api.ddc_result.side_effect = then_repeat(1, 0)
        self.input_at(1602)
        for now in range(1602, 1607):
            self.poll_at(now)
        self.assertEqual(api.method_calls[0], call.lock_screen())
        self.assertEqual(api.ddc.call_args_list, [call("wake")] * 2)

    def test_standby_that_cannot_start_returns_auto_lock_to_macos(self):
        api = self.dock_with_ddc()
        launch = self.launch_ddc.side_effect

        def too_many_processes(op):
            if op == "standby":
                raise BlockingIOError(35, "Resource temporarily unavailable")
            return launch(op)

        self.launch_ddc.side_effect = too_many_processes
        with self.assertLogs(level="WARNING") as log:
            self.poll_docked()
        self.assertEqual(len(log.output), 1)
        api.IOPMAssertionCreateWithName.assert_called_once()
        api.IOPMAssertionRelease.assert_called_once_with(42)

    def test_unreadable_console_on_touch_still_locks_before_the_wake(self):
        api = self.dock_with_ddc()
        self.poll_docked()
        self.console.return_value = None
        self.input_at(1602)
        self.lock.assert_not_called()
        self.poll_at(1602, locked=None)
        order = [c for c in api.mock_calls if c in (call.lock_screen(), call.ddc("wake"))]
        self.assertEqual(order, [call.lock_screen(), call.ddc("wake")])

    def test_reconnected_display_locks_then_wakes(self):
        api = self.dock_with_ddc()
        self.poll_docked()
        api.reset_mock()
        self.idle.lid.external_count.return_value = 0
        self.poll_at(1602, self.undocked)
        api.ddc.assert_not_called()
        self.idle.lid.external_count.return_value = 1
        self.poll_at(1603)  # Already unlocked again: waking the Dell must not lock a returned user.
        with patch.object(ddc, "launch_ddc") as wake:
            self.idle.stop(tamper_lock.StopMode.RESTART)
        wake.assert_not_called()  # The polling helper already confirmed the wake.
        order = [c for c in api.mock_calls if c in (call.lock_screen(), call.ddc("wake"))]
        self.assertEqual(order, [call.lock_screen(), call.ddc("wake")])
        self.lock.assert_called_once()

    def test_session_locks_before_either_panel_lights_up(self):
        api = self.open_dock()
        dark = [call.ddc("standby"), call.DisplayServicesSetBrightness(8, 0.0)]
        lit = [call.lock_screen(), call.DisplayServicesSetBrightness(8, 0.625), call.ddc("wake")]
        for case, standby in (
            ("standby fails", 1),
            ("console unreadable", 0),
            ("standby running", None),
            ("stalled", 0),
        ):
            with self.subTest(case=case):
                api.reset_mock()
                self.idle.last_input, self.idle.was_locked = 1000, False
                ddc._DDC_LOCK.write_bytes(b"")
                api.ddc_result.side_effect = lambda op: standby if op == "standby" else 0
                self.poll_docked(replace(self.docked, lid_closed=False))
                if case == "console unreadable" or case == "standby running":
                    self.console.return_value = None
                    self.input_at(1602)
                    self.poll_at(1602, locked=None)
                elif case == "stalled":
                    self.poll_at(1612)
                    self.poll_at(1613)
                else:
                    self.poll_at(1602)
                expected = dark + (lit[:2] if standby is None else lit)
                self.assertEqual([c for c in api.mock_calls if c in dark + lit], expected)
                with patch.object(ddc, "launch_ddc") as wake:
                    self.idle.stop(tamper_lock.StopMode.UNINSTALL)
                wake.assert_not_called()

    def test_lock_seen_only_by_worker_is_not_repeated_before_the_wake(self):
        api = self.dock_with_ddc()
        self.poll_docked()
        self.poll_at(1602, replace(self.docked, screen_locked=True))
        self.poll_at(1603)
        self.lock.assert_not_called()
        api.ddc.assert_called_with("wake")

    def test_failed_probe_repeats_only_when_display_set_changes_or_after_input(self):
        api = self.dock_with_ddc()
        api.ddc_result.side_effect = lambda op: int(op == "probe")
        self.poll_docked(replace(self.docked, external_displays=frozenset({101, 102})))
        api.ddc.assert_not_called()
        self.poll_at(1602, self.docked)  # Hardware change ends this idle interval.
        self.lock.assert_called_once()
        self.poll_at(1902)
        self.poll_at(1903, self.docked)
        self.poll_at(1904, self.docked)
        self.poll_at(2000, self.docked)
        self.poll_at(2001, replace(self.docked, external_displays=frozenset({102})))
        self.assertEqual(api.ddc.call_args_list, [call("probe"), call("probe")])
        api.IOPMAssertionCreateWithName.assert_not_called()

    def test_marker_stat_failure_does_not_block_probing(self):
        api = self.dock_with_ddc()
        with patch.object(ddc, "wake_obligation", side_effect=PermissionError):
            self.poll_docked()
        api.ddc.assert_any_call("probe")
        api.IOPMAssertionCreateWithName.assert_called_once()

    def test_video_defers_standby_then_ac_loss_locks_before_wake(self):
        api = self.dock_with_ddc()
        self.pmset.return_value = b'named: "Video Wake Lock"'
        self.poll_docked()
        api.IOPMAssertionCreateWithName.assert_called_once()
        self.assertNotIn(call("standby"), api.ddc.call_args_list)
        self.pmset.return_value = b""
        self.poll_at(1602, self.docked)
        api.ddc.assert_any_call("standby")
        api.reset_mock()
        self.idle.lid.on_ac.return_value = False
        self.poll_at(1603, replace(self.docked, ac_connected=False))
        self.assertEqual(api.method_calls[0], call.lock_screen())
        api.ddc.assert_called_once_with("wake")

    def test_ac_loss_before_the_threshold_leaves_auto_lock_to_macos(self):
        api = self.open_dock()
        opened = replace(self.docked, lid_closed=False)
        for now in (1000, 1001, 1300):
            self.poll_at(now)
        for now in (1301, 1302, 1303):
            self.poll_at(now, opened)
        api.IOPMAssertionCreateWithName.assert_called_once()
        self.idle.lid.on_ac.return_value = False
        for now in (1420, 1421, 1600, 1601, 1602):
            self.poll_at(now, replace(opened, ac_connected=False))
        api.IOPMAssertionRelease.assert_called_once_with(42)
        self.lock.assert_not_called()

    def test_probe_finishing_on_battery_does_not_qualify_the_display(self):
        api = self.open_dock()
        opened = replace(self.docked, lid_closed=False)
        api.ddc_result.side_effect = lambda op: None
        for now in (1000, 1001, 1300):
            self.poll_at(now)
        for now in (1301, 1302):
            self.poll_at(now, opened)
        api.ddc.assert_called_once_with("probe")
        self.idle.lid.on_ac.return_value = False
        self.poll_at(1303, replace(opened, ac_connected=False))
        api.ddc_result.side_effect = lambda op: 0
        for now in (1304, 1600, 1601, 1602):
            self.poll_at(now, replace(opened, ac_connected=False))
        api.IOPMAssertionCreateWithName.assert_not_called()
        self.lock.assert_not_called()

    def open_dock(self):
        api = self.dock_with_ddc()
        self.idle.lid.closed.return_value = False

        api.CGGetOnlineDisplayList.side_effect = online_displays(9, 8)
        api.CGDisplayIsBuiltin.side_effect = lambda entry: entry == 8
        return api

    def test_open_dock_dims_builtin_and_native_lock_wakes(self):
        api = self.open_dock()
        self.poll_docked(replace(self.docked, lid_closed=False))
        api.DisplayServicesSetBrightness.assert_called_once_with(8, 0.0)
        self.poll_at(1602, locked=True)
        self.lock.assert_not_called()
        api.DisplayServicesSetBrightness.assert_called_with(8, 0.625)
        self.assertEqual(api.ddc.call_args, call("wake"))

    def test_running_standby_defers_normal_wake_and_is_cancelled_on_stop(self):
        api = self.dock_with_ddc()
        api.ddc_result.side_effect = lambda op: None if op == "standby" else 0
        self.poll_docked()
        job = self.idle.hold.ddc_job[1]
        self.input_at(1602)
        self.poll_at(1602)
        self.assertEqual(api.ddc.call_args, call("standby"))

        def wake_after_reap(*, timeout):
            job.kill.assert_called_once_with()
            job.wait.assert_called_once_with(timeout=2)

        with (
            patch.object(ddc, "complete_wake", side_effect=wake_after_reap) as wake,
            patch.object(time, "sleep") as sleep,
        ):
            self.idle.stop(tamper_lock.StopMode.RESTART)
        self.assertEqual(api.ddc.call_args, call("standby"))
        wake.assert_called_once_with(timeout=4)
        sleep.assert_not_called()

    def test_second_core_graphics_display_prevents_standby(self):
        api = self.dock_with_ddc()
        self.real_mock_lid(api)

        api.CGGetOnlineDisplayList.side_effect = online_displays(9, 10)
        api.CGDisplayIsBuiltin.return_value = False
        self.poll_docked()
        self.assertNotIn(call("standby"), api.ddc.call_args_list)
        api.IOPMAssertionCreateWithName.assert_not_called()

    def test_failed_display_read_counts_as_a_detach_and_wakes_once_readable(self):
        api = self.dock_with_ddc()
        self.real_mock_lid(api)
        api.CGDisplayIsBuiltin.return_value = False
        self.poll_docked()
        api.ddc.assert_any_call("standby")
        online = api.CGGetOnlineDisplayList.side_effect
        api.CGGetOnlineDisplayList.side_effect = None
        api.CGGetOnlineDisplayList.return_value = -1
        self.poll_at(1602)
        self.lock.assert_called_once()
        api.CGGetOnlineDisplayList.side_effect = online
        self.poll_at(1603, locked=True)
        self.assertEqual(api.ddc.call_args, call("wake"))
        self.assertEqual(api.IOConnectCallScalarMethod.call_args.args[2][0], 1)

    def test_docked_brightness_restores_when_builtin_comes_back_online(self):
        api = self.dock_with_ddc()
        self.real_mock_lid(api, closed=False)

        def online(_limit, ids, count):
            ids[:2] = [9, 8]
            count._obj.value = 1 if api.CFBooleanGetValue.return_value else 2
            return 0

        api.CGGetOnlineDisplayList.side_effect = online
        api.CGDisplayIsBuiltin.side_effect = lambda entry: entry == 8
        brightness = api.DisplayServicesSetBrightness
        brightness.__name__ = "DisplayServicesSetBrightness"
        brightness.side_effect = lambda *_: -1 if api.CFBooleanGetValue.return_value else 0
        opened = replace(self.docked, lid_closed=False)
        self.poll_docked(opened)
        brightness.assert_called_once_with(8, 0.0)
        api.CFBooleanGetValue.return_value = True
        self.poll_at(1602)
        self.lock.assert_not_called()
        self.input_at(1603)
        self.poll_at(1603)
        brightness.assert_called_once_with(8, 0.0)
        api.CFBooleanGetValue.return_value = False
        self.poll_at(1604)
        brightness.assert_called_with(8, 0.625)
        self.assertFalse(self.idle.hold.failed)
        self.poll_at(1903)
        for now in (1904, 1905, 2202, 2203):
            self.poll_at(now, opened)
        self.assertEqual(api.ddc.call_args_list.count(call("standby")), 2)
