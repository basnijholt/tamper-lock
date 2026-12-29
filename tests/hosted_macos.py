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

from test_guard import RealAPITests

from tamper_lock import cli as command
from tamper_lock import service

_HOSTED_MACOS = sys.platform == "darwin" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"


def cli(*args: str) -> str:
    binary = Path(sys.executable).with_name("tamper-lock")
    result = subprocess.run(
        [binary, *args], timeout=20, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise RuntimeError(f"{args}: {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result.stdout


@unittest.skipUnless(_HOSTED_MACOS, "changes launchd jobs; disposable GitHub-hosted macOS only")
class HostedCLITests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.enterContext(chdir(home))
        self.enterContext(patch.object(service, "_LIVE_LOCK", Path(home) / "machine.lock"))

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
        self.assertFalse(manager.external())
        self.assertIsNone(manager.job(require_gui=True))
        self.assertIn("Not configured", cli("status"))
        # Use the real installer and launchd, but with the read-only runtime.
        # The public install command never accepts or silently adds --dry-run.
        manager.install(["--dry-run"])
        try:
            record = plistlib.loads(manager.plist.read_bytes())
            self.assertEqual(record["ProgramArguments"][0], sys.executable)
            self.assertEqual(record["ProgramArguments"][-1], "--dry-run")
            for _ in range(30):
                status = cli("status")
                if "CLI service running (PID " in status:
                    break
                time.sleep(0.2)
            else:
                self.fail(f"observer never started: {status}")
            self.assertIn("Input Monitoring is not verified", status)
        finally:
            # Exercise real launchd and parser; an observer has no lid override to reset.
            with patch("tamper_lock.guard.restore_after_uninstall") as restore:
                self.assertEqual(command.main(["uninstall"]), 0)
                restore.assert_called_once()
        self.assertFalse(manager.plist.exists())
        self.assertIsNone(manager.job(require_gui=True))
        self.assertTrue(manager.log.is_file())
        self.assertIn("Not configured", cli("status"))


if __name__ == "__main__":
    if not _HOSTED_MACOS:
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
