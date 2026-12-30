"""Exercise uninstall's real marker handling with fake display and lid APIs."""

import ctypes
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from tamper_lock import ddc, guard, hardware, service


class WakeMarkerTests(unittest.TestCase):
    def setUp(self):
        self.popen = subprocess.Popen
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.home / "ddc.lock"
        self.enterContext(patch.object(ddc, "_DDC_LOCK", self.marker))
        self.enterContext(patch.object(hardware, "is_console_user", return_value=True))
        self.console = self.enterContext(
            patch.object(hardware, "read_screen_locked", return_value=False)
        )
        self.enterContext(patch.object(signal, "alarm"))
        self.displays = self.enterContext(
            patch.object(hardware, "external_display_ids", return_value=frozenset({101}))
        )
        self.enterContext(patch.object(ctypes, "CDLL"))
        self.calls = Mock()
        self.lid = self.calls.lid
        self.lid.has_lid = True
        self.lid.closed.return_value = False
        self.enterContext(patch.object(hardware, "LidControl", return_value=self.lid))
        self.enterContext(patch.object(guard, "_lock_screen", self.calls.lock_screen))
        self.calls.panel.return_value = True
        self.enterContext(patch.object(ddc, "_ddc_panel", self.calls.panel))
        self.spawn = self.enterContext(
            patch.object(subprocess, "Popen", side_effect=self.spawn_child)
        )

    @staticmethod
    def spawn_child(argv, *, pass_fds, **_kwargs):
        ok = ddc._ddc_transfer(argv[-2], pass_fds[0])
        return Mock(**{"poll.return_value": int(not ok), "wait.return_value": int(not ok)})

    def test_empty_start_is_quiet_and_marked_start_wakes_and_clears(self):
        lock = Mock(side_effect=ddc.note_session_locked)
        hold = guard._DisplayHold(dry_run=False, lock=lock)
        hold.poll_ddc(True)
        self.spawn.assert_not_called()
        self.marker.touch()
        hold.poll_ddc(True)
        self.spawn.assert_not_called()
        self.marker.write_bytes(b"\0")
        guard._DisplayHold(dry_run=True, lock=lock).poll_ddc(True)
        self.spawn.assert_not_called()
        guard._DisplayHold(dry_run=False, lock=lock).poll_ddc(True)
        self.spawn.assert_called_once()
        lock.assert_called_once()
        self.calls.panel.assert_called_once_with("wake", 101)
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_ddc_cannot_start_wake_while_the_marker_still_owes_a_lock(self):
        self.marker.write_bytes(b"\0")
        with self.assertRaisesRegex(OSError, "before requesting the session lock"):
            ddc.launch_ddc("wake")
        self.spawn.assert_not_called()
        self.calls.panel.assert_not_called()
        self.assertEqual(self.marker.read_bytes(), b"\0")

        ddc.note_session_locked()
        ddc.complete_wake()
        self.calls.panel.assert_called_once_with("wake", 101)
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_pending_wake_retries_when_a_dark_reconnect_is_not_online(self):
        clock = self.enterContext(patch.object(time, "monotonic"))
        for online, recovered_at in ((0, 140), (1, 121)):
            with self.subTest(online=online):
                self.spawn.reset_mock()
                self.calls.reset_mock()
                self.displays.return_value = frozenset()
                self.marker.write_bytes(b"\0")
                lock = Mock(side_effect=ddc.note_session_locked)
                hold = guard._DisplayHold(dry_run=False, lock=lock)

                for now in range(100, 121):
                    clock.return_value = now
                    hold.poll_ddc(0)
                self.assertEqual(self.spawn.call_count, 2)  # At startup and once after 20s.
                self.calls.panel.assert_not_called()
                self.assertEqual(self.marker.read_bytes(), b"\0\0")

                self.displays.return_value = frozenset({101})
                for now in range(121, recovered_at):
                    clock.return_value = now
                    hold.poll_ddc(0)
                self.assertEqual(self.spawn.call_count, 2)
                clock.return_value = recovered_at
                hold.poll_ddc(online)
                self.assertEqual(self.spawn.call_count, 3)
                lock.assert_called_once_with()
                self.calls.panel.assert_called_once_with("wake", 101)
                self.assertEqual(self.marker.read_bytes(), b"")

                clock.return_value += 20
                hold.poll_ddc(0)
                self.assertEqual(self.spawn.call_count, 3)  # Cleared debt stays quiet.

    def test_background_wake_retry_does_not_undo_deliberate_standby(self):
        self.marker.write_bytes(b"\0")
        lock = Mock(side_effect=ddc.note_session_locked)
        hold = guard._DisplayHold(dry_run=False, lock=lock, dell_standby=True)
        hold.probed = hold.brightness_checked = True
        with patch.object(time, "monotonic", side_effect=(100, 120, 140)):
            for _ in range(3):
                hold.poll_ddc(0)
        self.spawn.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(self.marker.read_bytes(), b"\0")

    def test_uninstall_leaves_invalid_marker_and_target_untouched(self):
        self.console.return_value = True  # Also exercise the native-lock marker update.
        for kind, content in (
            ("file", b"unrelated text"),
            ("file", b"a"),
            ("file", b"ab"),
            ("symlink", b"\0"),
            ("hardlink", b"\0"),
        ):
            with (
                self.subTest(kind=kind, content=content),
                tempfile.TemporaryDirectory(dir=self.home) as scratch,
            ):
                marker = Path(scratch) / "ddc.lock"
                target = marker if kind == "file" else Path(scratch) / "other-file"
                target.write_bytes(content)
                if kind == "symlink":
                    marker.symlink_to(target)
                elif kind == "hardlink":
                    os.link(target, marker)
                with patch.object(ddc, "_DDC_LOCK", marker):
                    with self.assertRaises(OSError):
                        guard.restore_after_uninstall()
                    with self.assertRaises(OSError):
                        ddc.launch_ddc("standby")
                self.spawn.assert_not_called()
                self.calls.lock_screen.assert_not_called()
                self.calls.panel.assert_not_called()
                self.assertEqual(target.read_bytes(), content)

    def test_uninstall_leaves_fifo_marker_untouched(self):
        os.mkfifo(self.marker)
        with self.assertRaises(OSError):
            guard.restore_after_uninstall()
        self.spawn.assert_not_called()
        self.assertTrue(self.marker.is_fifo())

    def test_uninstall_on_lidless_desktop_does_not_lock_or_set_lid_sleep(self):
        self.lid.has_lid = False
        self.lid.closed.return_value = None
        guard.restore_after_uninstall()
        self.lid.set_awake.assert_not_called()
        self.calls.lock_screen.assert_not_called()
        self.spawn.assert_not_called()

    def test_wake_helper_revalidates_marker_on_reserved_bus(self):
        self.marker.write_bytes(b"ab")
        with self.marker.open("r+b") as bus, self.assertRaises(OSError):
            ddc._ddc_transfer("wake", bus.fileno())
        self.calls.panel.assert_not_called()
        self.assertEqual(self.marker.read_bytes(), b"ab")

    def test_uninstall_wakes_valid_legacy_marker_and_locks_if_owed(self):
        for content, locked, expected in (
            (b"\0", False, [call.lock_screen(), call.panel("wake", 101)]),
            (b"\0", True, [call.panel("wake", 101)]),
            (b"\0\0", False, [call.panel("wake", 101)]),
        ):
            with self.subTest(content=content, locked=locked):
                self.calls.reset_mock()
                self.console.return_value = locked
                self.marker.write_bytes(content)
                guard.restore_after_uninstall()
                self.assertEqual(
                    [c for c in self.calls.mock_calls if c[0] in ("lock_screen", "panel")],
                    expected,
                )
                self.assertEqual(self.marker.read_bytes(), b"")

    def test_uninstall_still_wakes_if_lid_setup_fails(self):
        self.marker.write_bytes(b"\0")
        with (
            patch.object(hardware, "LidControl", side_effect=OSError("lid unavailable")),
            self.assertRaisesRegex(OSError, "hardware recovery failed: lid unavailable"),
        ):
            guard.restore_after_uninstall()
        self.calls.lock_screen.assert_called_once_with()
        self.calls.panel.assert_called_once_with("wake", 101)
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_stop_restores_lid_on_cancellation_failure_before_any_wake(self):
        self.lid.on_ac.return_value = False
        child = self.calls.child
        child.poll.return_value = None
        child.wait.side_effect = subprocess.TimeoutExpired("standby", 2)

        def spawn(argv, **kwargs):
            return child if argv[-2] == "standby" else self.spawn_child(argv, **kwargs)

        self.spawn.side_effect = spawn
        for mode in (guard.StopMode.RESTART, guard.StopMode.PERMANENT):
            with self.subTest(mode=mode):
                self.calls.reset_mock()
                idle = guard.PhysicalIdle(dry_run=False)
                idle.lid = self.lid
                self.assertTrue(idle.hold.start_ddc("standby"))
                with self.assertRaises(subprocess.TimeoutExpired):
                    idle.stop(mode)
                expected = [call.child.wait(timeout=2), call.lid.set_awake(False)]
                if mode is guard.StopMode.PERMANENT:
                    expected += [call.lock_screen(), call.panel("wake", 101)]
                effects = ("child.wait", "lid.set_awake", "lock_screen", "panel")
                self.assertEqual([c for c in self.calls.mock_calls if c[0] in effects], expected)
                self.assertEqual(
                    self.marker.read_bytes(), b"" if mode is guard.StopMode.PERMANENT else b"\0"
                )

    def test_managed_restart_reaps_real_inflight_wake_before_releasing_live_guard(self):
        self.enterContext(patch.object(service, "_LIVE_LOCK", self.home / "machine.lock"))
        self.marker.write_bytes(b"\0\0")
        idle = guard.PhysicalIdle(dry_run=False)
        idle.lid = self.lid
        self.lid.on_ac.return_value = True

        def wedged(_argv, **kwargs):
            return self.popen(
                [sys.executable, "-I", "-S", "-c", "import time; time.sleep(60)"], **kwargs
            )

        with service.live_guard():
            self.spawn.side_effect = wedged
            self.assertTrue(idle.hold.start_ddc("wake"))
            child = idle.hold.ddc_job[1]

            def no_display_on_stop(argv, **kwargs):
                self.assertIsNotNone(child.returncode, "in-flight wake was not reaped")
                return self.spawn_child(argv, **kwargs)

            try:
                self.spawn.side_effect = no_display_on_stop
                self.displays.return_value = frozenset()
                with self.assertLogs(level="WARNING") as log:
                    idle.stop(guard.StopMode.RESTART)
                self.assertIn("Dell wake recovery failed", log.output[0])
                self.assertEqual(self.spawn.call_count, 2)
                self.assertEqual(self.marker.read_bytes(), b"\0\0")
                self.lid.set_awake.assert_not_called()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)
        with service.live_guard():
            self.spawn.side_effect = self.spawn_child
            self.displays.return_value = frozenset({101})
            replacement = guard.PhysicalIdle(dry_run=False)
            self.lid.external_count.return_value = 0  # CoreGraphics need not list a dark panel.
            self.lid.external_attached.return_value = True
            replacement.lid = self.lid
            replacement.poll_hardware(allow_hold=False)
        self.assertEqual(self.marker.read_bytes(), b"")

    def test_uninstall_waits_for_real_wake_child_after_bootout_and_reports_failures(self):
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(service, "_LIVE_LOCK", self.home / "machine.lock"))
        self.enterContext(patch.object(service, "_SYSTEM_AGENTS", ()))
        self.enterContext(patch.object(ddc, "WAKE_SECONDS", 1))
        manager = service.Service()

        def launchctl(*args):
            nonlocal loaded
            if args[0] == "bootstrap":
                loaded = True
            elif args[0] == "bootout":
                loaded = False
            elif loaded:
                return subprocess.CompletedProcess(args, 0, f"\tpath = {manager.plist}\n", "")
            else:
                return subprocess.CompletedProcess(args, 1, "", "Could not find service")
            return subprocess.CompletedProcess(args, 0, "", "")

        self.enterContext(patch.object(service, "_launchctl", side_effect=launchctl))
        for outcome in ("success", "spawn", "import", "unconfirmed", "hung"):
            with self.subTest(outcome=outcome):
                loaded = False
                manager.install([])
                self.marker.write_bytes(b"\0")
                self.calls.lock_screen.reset_mock()
                gate = self.home / "send-wake"
                child = None

                def spawn(argv, *, pass_fds, **kwargs):
                    nonlocal child
                    self.assertFalse(loaded)
                    self.assertFalse(manager.plist.exists())
                    self.calls.lock_screen.assert_called_once_with()
                    if outcome == "spawn":
                        raise OSError("could not spawn interpreter")
                    code = {
                        "success": "while not os.path.exists(sys.argv[2]): time.sleep(0.01)\n"
                        "os.ftruncate(int(sys.argv[1]), 0)",
                        "import": "import not_a_real_tamper_lock_module",
                        "hung": "time.sleep(60)",
                        "unconfirmed": "pass",
                    }[outcome]
                    child = self.popen(
                        [
                            argv[0],
                            "-I",
                            "-S",
                            "-c",
                            "import os, sys, time\n" + code,
                            str(pass_fds[0]),
                            str(gate),
                        ],
                        pass_fds=pass_fds,
                        **kwargs,
                    )
                    if outcome == "success":
                        wait = child.wait

                        def on_wait(*args, **kwargs):
                            self.assertIsNone(child.returncode)
                            self.assertEqual(self.marker.read_bytes(), b"\0\0")
                            gate.touch()  # The real child cannot finish before uninstall waits.
                            return wait(*args, **kwargs)

                        child.wait = on_wait
                    return child

                self.spawn.side_effect = spawn
                try:
                    if outcome == "success":
                        self.assertTrue(manager.uninstall())
                        self.assertEqual(self.marker.read_bytes(), b"")
                    else:
                        with self.assertRaisesRegex(OSError, "wake"):
                            manager.uninstall()
                        self.assertEqual(self.marker.read_bytes(), b"\0\0")
                    if child is not None:
                        self.assertIsNotNone(child.returncode)
                    self.assertFalse(loaded)
                    self.assertFalse(manager.plist.exists())
                finally:
                    if child is not None and child.poll() is None:
                        child.kill()
                        child.wait(timeout=3)
