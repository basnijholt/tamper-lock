"""Disposable GitHub-hosted macOS only; fail rather than skip these checks."""

import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from guard_fixtures import HOSTED_MACOS
from test_native_macos import RealAPITests

from tamper_lock import cli as command
from tamper_lock import service


def cli(*args: str) -> str:
    binary = Path(sys.executable).with_name("tamper-lock")
    result = subprocess.run(
        [binary, *args], timeout=20, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise RuntimeError(f"{args}: {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


@unittest.skipUnless(HOSTED_MACOS, "changes launchd jobs; disposable GitHub-hosted macOS only")
class HostedCLITests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.enterContext(chdir(home))

    def test_installed_dry_run_shuts_down_cleanly_on_sighup(self):
        command = [sys.executable, "-I", "-m", "tamper_lock", "run", "--dry-run"]
        with subprocess.Popen(command, stderr=subprocess.PIPE, text=True) as child:
            try:
                # Give the observer time to enter the run loop.
                time.sleep(3)
                child.send_signal(signal.SIGHUP)
                _, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, stderr)
                self.assertNotIn("Physical idle monitoring unavailable", stderr)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_launchagent_lifecycle_with_observer_not_live_guard(self):
        service.check_persistent_python()
        manager = service.Service()
        self.assertFalse(manager._external())
        self.assertIsNone(manager._job(require_gui=True))
        self.assertIn("Not configured", cli("status"))
        # Use the real installer and launchd, but with the read-only runtime.
        # The public install command never accepts or silently adds --dry-run.
        manager.install(["--dry-run"])

        def running_with_guard(previous_pid=None):
            for _ in range(100):  # Allow for the 5-second launchd throttle and observer startup.
                job = manager._job(require_gui=True)
                if job and job.pid and job.pid != previous_pid:
                    try:
                        with service.live_guard(read_only=True):
                            pass
                    except service.ServiceError as exc:
                        self.assertIn("holds the lock", str(exc))
                        return job.pid
                time.sleep(0.2)
            self.fail("observer never acquired the live guard")

        try:
            record = plistlib.loads(manager.plist.read_bytes())
            self.assertEqual(record["ProgramArguments"][0], sys.executable)
            self.assertEqual(record["ProgramArguments"][-1], "--dry-run")
            first_pid = running_with_guard()
            self.assertIn("Input Monitoring is not verified", cli("status"))
            subprocess.run(
                ["/bin/launchctl", "kill", "SIGTERM", manager.target], timeout=15, check=True
            )
            running_with_guard(previous_pid=first_pid)
        finally:
            # Exercise real launchd and parser; an observer has no lid override to reset.
            with patch("tamper_lock.guard.restore_after_uninstall") as restore:
                self.assertEqual(command.main(["uninstall"]), 0)
                restore.assert_called_once_with()
        with service.live_guard(read_only=True):  # The observer handed the lock back.
            self.assertFalse(manager.plist.exists())
        self.assertIsNone(manager._job(require_gui=True))
        self.assertTrue(manager.log.is_file())
        self.assertIn("Not configured", cli("status"))


if __name__ == "__main__":
    if not HOSTED_MACOS:
        sys.exit("Refusing macOS API and launchd checks outside a disposable GitHub-hosted Mac")
    with tempfile.TemporaryDirectory() as home:
        os.environ["HOME"] = home
        os.chdir(home)
        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromTestCase(case)
            for case in (RealAPITests, HostedCLITests)
        )
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(not result.wasSuccessful() or bool(result.skipped) or result.testsRun != 3)
