"""Expose a hosted macOS binding check without running it in the portable suite."""

import subprocess
import unittest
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
            *map(tamper_lock.ctypes.CDLL, (tamper_lock.IOKIT, tamper_lock.CORE_FOUNDATION)),
            dry_run=False,
        )
        print("closed", lid.closed(), "on AC", lid.on_ac(), "docked", lid.external_count())
        self.addCleanup(lid.set_awake, False)
        lid.set_awake(True)  # Raises if macOS refuses.
        hold = tamper_lock._DisplayHold(dry_run=False, lock=Mock())
        self.addCleanup(hold.release)
        hold.poll(1000, confirmed=True, dim_due=False)
        self.assertIn(
            b"Physical idle lock",
            subprocess.check_output(("/usr/bin/pmset", "-g", "assertions"), timeout=5),
        )
        hold.release()
        self.assertFalse(hold.failed)
        self.assertNotIn(
            b"Physical idle lock",
            subprocess.check_output(("/usr/bin/pmset", "-g", "assertions"), timeout=5),
        )
