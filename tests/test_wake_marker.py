"""Exercise uninstall's real marker handling with fake display and lid APIs."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from tamper_lock import ddc, guard


class WakeMarkerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.home / "ddc.lock"
        self.enterContext(patch.object(ddc, "_DDC_LOCK", self.marker))
        self.enterContext(patch.object(guard.hardware, "is_console_user", return_value=True))
        self.console = self.enterContext(
            patch.object(guard, "read_screen_locked", return_value=False)
        )
        self.enterContext(patch.object(ddc.signal, "alarm"))
        self.enterContext(patch.object(ddc, "external_display_ids", return_value=frozenset({101})))
        self.enterContext(patch.object(guard.ctypes, "CDLL"))
        self.calls = Mock()
        self.lid = self.calls.lid
        self.lid.closed.return_value = False
        self.enterContext(patch.object(guard, "LidControl", return_value=self.lid))
        self.enterContext(patch.object(guard, "_lock_screen", self.calls.lock_screen))
        self.calls.panel.return_value = True
        self.enterContext(patch.object(ddc, "_ddc_panel", self.calls.panel))
        self.spawn = self.enterContext(
            patch.object(ddc.subprocess, "Popen", side_effect=self.spawn_child)
        )

    @staticmethod
    def spawn_child(argv, *, pass_fds, **_kwargs):
        ok = ddc._ddc_transfer(argv[-2], pass_fds[0])
        return Mock(**{"poll.return_value": int(not ok)})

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
                    guard.restore_after_uninstall(17)
                    with self.assertRaises(OSError):
                        ddc.launch_ddc("standby", live_fd=17)
                self.spawn.assert_not_called()
                self.calls.lock_screen.assert_not_called()
                self.calls.panel.assert_not_called()
                self.assertEqual(target.read_bytes(), content)

    def test_uninstall_leaves_fifo_marker_untouched(self):
        os.mkfifo(self.marker)
        guard.restore_after_uninstall(17)
        self.spawn.assert_not_called()
        self.assertTrue(self.marker.is_fifo())

    def test_wake_helper_revalidates_marker_after_taking_the_bus_lock(self):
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
                guard.restore_after_uninstall(17)
                self.assertEqual(
                    [c for c in self.calls.mock_calls if c[0] in ("lock_screen", "panel")],
                    expected,
                )
                self.assertEqual(self.marker.read_bytes(), b"")
