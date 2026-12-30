"""Expose a hosted macOS binding check without running it in the portable suite."""

import ctypes
import subprocess
import unittest
from contextlib import ExitStack
from unittest.mock import Mock

from guard_fixtures import HOSTED_MACOS, isolate_marker

from tamper_lock import guard as tamper_lock
from tamper_lock import hardware


@unittest.skipUnless(
    HOSTED_MACOS,
    "changes power settings, so only on a disposable GitHub Mac",
)
class RealAPITests(unittest.TestCase):
    def setUp(self):
        isolate_marker(self)

    def test_lid_control_and_hold(self):
        lid = hardware.LidControl(
            *map(ctypes.CDLL, (hardware.IOKIT, hardware.CORE_FOUNDATION)),
            dry_run=False,
        )
        print("closed", lid.closed(), "on AC", lid.on_ac(), "docked", lid.external_count())
        self.addCleanup(lid.set_awake, False)
        lid.set_awake(True)  # Raises if macOS refuses.
        hold = tamper_lock._DisplayHold(dry_run=False, lock=Mock())
        self.addCleanup(hold.release)
        hold.poll(1000, confirmed=True, dim_due=False)

        def assertions():
            return subprocess.check_output(("/usr/bin/pmset", "-g", "assertions"), timeout=5)

        display = b"Physical idle lock"
        system = b'PreventSystemSleep named: "Closed lid AC recovery"'
        with ExitStack() as cleanup:
            cleanup.callback(
                tamper_lock._create_assertion(b"PreventSystemSleep", b"Closed lid AC recovery")
            )
            current = assertions()
            self.assertIn(display, current)
            self.assertIn(system, current)
            hold.release()
            self.assertFalse(hold.failed)
            current = assertions()
            self.assertNotIn(display, current)
            self.assertIn(system, current)
        self.assertNotIn(system, assertions())
