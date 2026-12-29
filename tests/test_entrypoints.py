"""Run packaged entry points outside the checkout without touching a display."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class EntrypointTests(unittest.TestCase):
    def test_cli_and_ddc_child_from_outside_checkout(self):
        source = Path(__file__).resolve().parents[1] / "src"
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            child_environment = {**os.environ, "HOME": str(home)}
            # An empty marker lets the real wake child exit without enumerating a monitor.
            marker = home / ".tamper-lock-ddc.lock"
            marker.touch()
            script = (
                "import sys; "
                "sys.path.insert(0, sys.argv[1]) if sys.argv[1] else None; "
                "from tamper_lock import service; "
                "from tamper_lock.ddc import launch_ddc; "
                "service._LIVE_LOCK = 'machine.lock'\n"
                "with service.live_guard() as live_fd:\n"
                "    child = launch_ddc('wake', live_fd=live_fd)\n"
                "assert child.args[0] == sys.executable\n"
                "raise SystemExit(child.wait(timeout=6))"
            )
            commands = [
                [sys.executable, "-I", "-S", str(source), "run", "--help"],
                [sys.executable, "-I", "-S", "-c", script, str(source)],
            ]
            if os.environ.get("TAMPER_LOCK_TEST_WHEEL") == "1":
                commands.extend(
                    [
                        [str(Path(sys.executable).with_name("tamper-lock")), "run", "--help"],
                        [sys.executable, "-I", "-m", "tamper_lock", "run", "--help"],
                        [sys.executable, "-I", "-c", script, ""],
                    ]
                )
            for command in commands:
                with self.subTest(command=command):
                    result = subprocess.run(
                        command,
                        cwd=home,
                        env=child_environment,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if command[-1] == "--help":
                        self.assertIn("--dell-standby", result.stdout)
                        self.assertIn("default: 600", " ".join(result.stdout.split()))
            self.assertEqual(marker.stat().st_size, 0)
