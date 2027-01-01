"""Exercise the public parser and lifecycle without a real launchd or guard."""

import ctypes
import errno
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from tamper_lock import cli, ddc, service

_CLI_AGENT = {"TAMPER_LOCK_OWNER": "tamper-lock-cli-v1"}
_POWERCHIME_DOMAIN = "com.apple.PowerChime"
_POWERCHIME_KEY = "ChimeOnNoHardware"


def _defaults_call(*args):
    return call(["/usr/bin/defaults", *args], check=True, capture_output=True, timeout=5)


_USER_EXPORT = _defaults_call("export", _POWERCHIME_DOMAIN, "-")
_HOST_EXPORT = _defaults_call("-currentHost", "export", _POWERCHIME_DOMAIN, "-")
_WRITE = _defaults_call("write", _POWERCHIME_DOMAIN, _POWERCHIME_KEY, "-bool", "true")
_EXPORTS = [_USER_EXPORT, _HOST_EXPORT]
_SET_AND_VERIFY = [*_EXPORTS, _WRITE, _USER_EXPORT]


class CLITests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(service, "_LIVE_LOCK", self.home / "machine.lock"))
        self.enterContext(patch.object(ddc, "_DDC_LOCK", self.home / "ddc.lock"))
        self.console = self.enterContext(
            patch("tamper_lock.hardware.is_console_user", return_value=True)
        )
        self.enterContext(patch.object(os, "geteuid", return_value=501))
        self.enterContext(patch.object(service, "_SYSTEM_AGENTS", (self.home / "external",)))
        self.plist = self.home / "Library/LaunchAgents/tamper-lock.plist"
        self.foreign = self.home / "external/org.nixos.tamper-lock.plist"
        self.job_path, self.pid = None, None
        self.calls = []
        self.bootstrap_error = self.bootstrap_timeout = self.bootout_error = self.no_gui = False
        self.enterContext(patch.object(service, "_launchctl", side_effect=self.launchctl))
        self.enterContext(patch.object(service, "check_persistent_python"))
        self.guard = self.enterContext(
            patch("tamper_lock.monitor.run_physical_idle", return_value=0)
        )
        self.recover = self.enterContext(patch("tamper_lock.guard.restore_after_uninstall"))

    def launchctl(self, *args):
        self.calls.append(args)
        rc, out, err = 0, "", ""
        if args[0] == "print":
            if self.no_gui:
                rc, err = 125, "Could not find domain for"
            elif self.job_path is None:
                rc, err = 113, 'Could not find service "org.nixos.tamper-lock"'
            else:
                out = f"job = {{\n\tpath = {self.job_path}\n"
                if self.pid is not None:
                    out += f"\tpid = {self.pid}\n"
        elif args[0] == "bootstrap":
            if self.bootstrap_error:
                rc, err = 5, "Bootstrap failed"
            else:
                self.job_path = args[-1]
                if self.bootstrap_timeout:
                    raise subprocess.TimeoutExpired(args, 15)
        elif args[0] == "bootout":
            if self.bootout_error:
                rc, err = 5, "Boot-out failed"
            else:
                self.job_path = None
        return subprocess.CompletedProcess(args, rc, out, err)

    def invoke(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = cli.main(args)
        return code, out.getvalue()

    def assert_suppression(self, expected_calls, *responses, error=None):
        results = [
            value
            if isinstance(value, Exception)
            else subprocess.CompletedProcess(
                [], 0, plistlib.dumps(value) if isinstance(value, (dict, list)) else value
            )
            for value in responses
        ]
        with (
            patch.object(subprocess, "run", side_effect=results) as defaults,
            patch.object(service, "Service", side_effect=AssertionError),
            patch.object(service, "live_guard", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.main(("suppress-charging-wake",))
        self.console.assert_not_called()
        self.assertEqual(defaults.call_args_list, expected_calls)
        self.assertEqual(code, 1 if error is not None else 0)
        if error is None:
            self.assertEqual(err.getvalue(), "")
        else:
            self.assertEqual(out.getvalue(), "")
            self.assertIn(error, err.getvalue())
        return out.getvalue()

    def test_suppress_charging_wake_writes_and_verifies_as_non_console_user(self):
        self.console.return_value = False
        true = {_POWERCHIME_KEY: True}
        self.assertIn(
            "next launch", self.assert_suppression(_SET_AND_VERIFY, {"Other": False}, {}, b"", true)
        )
        self.assertEqual(self.assert_suppression(_EXPORTS, true, {}), "")

    def test_suppress_charging_wake_leaves_existing_settings_alone(self):
        for user, host in (
            ({_POWERCHIME_KEY: False}, {}),
            ({_POWERCHIME_KEY: 1}, {}),
            ({_POWERCHIME_KEY: "true"}, {}),
            ({"ChimeOnAllHardware": False}, {}),
            ({_POWERCHIME_KEY: True}, {"ChimeOnAllHardware": True}),
            ({}, {_POWERCHIME_KEY: True}),
        ):
            with self.subTest(user=user, host=host):
                self.assert_suppression(_EXPORTS, user, host, error="left unchanged")

    def test_suppress_charging_wake_refuses_unreadable_scopes(self):
        self.assert_suppression([_USER_EXPORT], b"", error="could not read")
        for invalid in (
            b"",
            b"<?xml version='1.0'?><plist>",
            b"<?xml version='1.0'?><plist><key>invalid</key></plist>",
            b"<?xml version='1.0'?><plist><date>invalid</date></plist>",
            [],
            subprocess.CalledProcessError(1, "/usr/bin/defaults"),
            subprocess.TimeoutExpired("/usr/bin/defaults", 5),
        ):
            with self.subTest(invalid=invalid):
                self.assert_suppression(_EXPORTS, {}, invalid, error="could not read")

    def test_suppress_charging_wake_does_not_retry_or_undo_a_failed_write(self):
        for responses in (
            (subprocess.CalledProcessError(1, "/usr/bin/defaults"),),
            (b"", {_POWERCHIME_KEY: 1}),
            (b"", subprocess.TimeoutExpired("/usr/bin/defaults", 5)),
        ):
            with self.subTest(responses=responses):
                self.assert_suppression(
                    _SET_AND_VERIFY[: 2 + len(responses)],
                    {},
                    {},
                    *responses,
                    error="check the user preference manually",
                )

    def test_suppress_charging_wake_requires_non_root_macos(self):
        for platform, uid in (("linux", 501), ("darwin", 0)):
            with (
                self.subTest(platform=platform, uid=uid),
                patch.object(sys, "platform", platform),
                patch.object(os, "geteuid", return_value=uid),
            ):
                self.assert_suppression([], error="without sudo")

    def test_service_commands_do_not_touch_powerchime(self):
        with patch.object(subprocess, "run", side_effect=AssertionError):
            for command in ("status", "run", "install", "uninstall"):
                with self.subTest(command=command):
                    self.assertEqual(self.invoke(command)[0], 0)

    def test_run_shares_flags_with_installed_agent_and_keeps_python_spelling(self):
        flags = ("--idle-seconds", "21", "--battery-grace-seconds", "0", "--dell-standby")
        self.assertEqual(self.invoke("run", *flags)[0], 0)
        idle = self.guard.call_args.args[0]
        self.assertEqual((idle.settings.idle_seconds, idle.settings.battery_grace_seconds), (21, 0))
        self.assertTrue(idle.settings.dell_standby)
        self.assertFalse(self.guard.call_args.kwargs["managed"])
        interpreter = str(self.home / "durable venv/bin/python")
        with patch.object(sys, "executable", interpreter):
            self.assertEqual(self.invoke("install", *flags)[0], 0)
        record = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(record["Label"], "org.nixos.tamper-lock")
        self.assertEqual(record["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(
            record["ProgramArguments"], [interpreter, "-I", "-m", "tamper_lock", "run", *flags]
        )
        self.assertTrue(record["KeepAlive"])

    def test_invalid_options_fail_before_doing_work(self):
        for args in (
            ("run", "--idle-seconds", "0"),
            ("install", "--battery-grace-seconds", "-1"),
            ("install", "--dry-run"),
        ):
            with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                self.invoke(*args)
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.calls, [])
        self.guard.assert_not_called()

    def test_status_distinguishes_missing_unloaded_loaded_and_running(self):
        self.assertIn("Not configured", self.invoke("status")[1])
        self.assertEqual(self.invoke("install")[0], 0)
        path, self.job_path = self.job_path, None
        self.assertIn("not loaded", self.invoke("status")[1])
        self.job_path = path
        self.assertIn("loaded, not running", self.invoke("status")[1])
        self.pid = 123
        self.assertIn("running (PID 123)", self.invoke("status")[1])

    def test_conflicting_owners_are_not_touched(self):
        for configured, loaded in ((True, False), (False, True)):
            with self.subTest(configured=configured, loaded=loaded):
                if configured:
                    self.foreign.parent.mkdir()
                    self.foreign.symlink_to(self.home / "missing")
                self.job_path = str(self.foreign) if loaded else None
                for cmd in ("install", "run", "uninstall"):
                    self.assertNotEqual(self.invoke(cmd)[0], 0)
                self.assertNotIn("bootstrap", [call[0] for call in self.calls])
                self.assertNotIn("bootout", [call[0] for call in self.calls])
                if configured:
                    self.assertTrue(self.foreign.is_symlink())
                    self.foreign.unlink()
        self.guard.assert_not_called()
        self.recover.assert_not_called()

    def test_existing_unknown_file_is_not_taken_over(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("user data")
        for command in ("install", "run", "uninstall"):
            self.assertNotEqual(self.invoke(command)[0], 0)
        self.assertEqual(self.plist.read_text(), "user data")

    def test_managed_pid_runs_but_foreground_and_second_live_loop_are_refused(self):
        self.job_path = str(self.foreign)
        self.pid = os.getpid() + 1
        self.assertNotEqual(self.invoke("run")[0], 0)
        self.pid = os.getpid()
        self.assertEqual(self.invoke("run")[0], 0)
        self.assertTrue(self.guard.call_args.kwargs["managed"])
        self.job_path, self.pid = None, None
        self.assertEqual(self.invoke("install")[0], 0)
        self.pid = os.getpid()
        with patch.dict(os.environ, _CLI_AGENT):
            self.assertEqual(self.invoke("run")[0], 0)
        self.assertTrue(self.guard.call_args.kwargs["managed"])
        self.assertEqual(self.invoke("uninstall")[0], 0)
        self.guard.reset_mock()
        self.job_path, self.pid = None, None
        with service.live_guard():
            self.assertNotEqual(self.invoke("run")[0], 0)
            self.assertNotEqual(self.invoke("install")[0], 0)
        self.guard.assert_not_called()

    def test_second_gui_user_waits_until_first_guards_cleanup_releases_machine_lock(self):
        second_home = self.home / "second-user"
        second_home.mkdir()
        with (
            patch.object(Path, "home", return_value=second_home),
            patch.object(os, "geteuid", return_value=502),
        ):
            with service.live_guard():
                code, output = self.invoke("run")
                self.assertNotEqual(code, 0)
                self.assertIn("holds the lock", output)
                self.guard.assert_not_called()
            self.assertEqual(self.invoke("run")[0], 0)

    def test_uninstall_rechecks_console_after_bootout_before_recovery(self):
        self.assertEqual(self.invoke("install")[0], 0)

        def switch_during_bootout(*args):
            if args[0] == "bootout":
                self.console.return_value = False
            return self.launchctl(*args)

        service._launchctl.side_effect = switch_during_bootout
        code, output = self.invoke("uninstall")
        self.assertNotEqual(code, 0)
        self.assertIn("console", output)
        self.assertIsNone(self.job_path)
        self.assertTrue(self.plist.exists())
        self.recover.assert_not_called()

    def test_inactive_user_cannot_bootout_service_and_restore_machine_power(self):
        self.assertEqual(self.invoke("install")[0], 0)
        self.console.return_value = False
        code, output = self.invoke("uninstall")
        self.assertNotEqual(code, 0)
        self.assertIn("console", output)
        self.assertNotIn("bootout", [call[0] for call in self.calls])
        self.assertTrue(self.plist.exists())
        self.recover.assert_not_called()

    def test_inactive_cli_agent_exits_quietly_before_contending_for_guard(self):
        self.console.return_value = False
        with patch.dict(os.environ, _CLI_AGENT):
            self.assertEqual(self.invoke("run"), (0, ""))
        self.assertEqual(self.calls, [])
        self.guard.assert_not_called()

    def test_orphaned_cli_job_cannot_start_the_guard(self):
        for path in (None, str(self.plist)):
            self.job_path, self.pid = path, os.getpid()
            with patch.dict(os.environ, _CLI_AGENT):
                self.assertNotEqual(self.invoke("run")[0], 0)
        self.guard.assert_not_called()

    def test_dry_run_does_not_touch_launchd_or_acquire_live_guard_lock(self):
        with patch.object(service, "live_guard", side_effect=AssertionError):
            self.assertEqual(self.invoke("run", "--dry-run")[0], 0)
        self.assertTrue(self.guard.call_args.args[0].dry_run)
        self.assertEqual(self.calls, [])

    def test_live_run_needs_aqua_but_dry_run_and_status_do_not(self):
        self.no_gui = True
        self.assertNotEqual(self.invoke("run")[0], 0)
        self.guard.assert_not_called()
        self.assertEqual(self.invoke("status")[0], 0)
        self.assertEqual(self.invoke("run", "--dry-run")[0], 0)

    def test_managed_observer_enters_the_existing_live_guard_read_only(self):
        manager = service.Service()
        manager.install(["--dry-run"])
        self.pid = os.getpid()

        def run(idle, *, managed, **_kwargs):
            self.assertTrue(managed)
            self.assertTrue(idle.dry_run)
            with self.assertRaisesRegex(service.ServiceError, "holds the lock"):
                with service.live_guard():
                    self.fail("managed observer did not acquire the live guard")
            return 0

        self.guard.side_effect = run
        with patch.dict(os.environ, _CLI_AGENT):
            self.assertEqual(self.invoke("run", "--dry-run"), (0, ""))
            lock = service._LIVE_LOCK
            lock.unlink()
            self.assertNotEqual(self.invoke("run", "--dry-run")[0], 0)
            self.assertFalse(lock.exists())
        self.guard.assert_called_once()

    def test_install_leaves_desktop_power_and_display_alone(self):
        with patch.object(ctypes, "CDLL", side_effect=AssertionError):
            self.assertEqual(self.invoke("install")[0], 0)
        self.assertTrue(self.plist.exists())

    def test_bootstrap_failure_and_missing_gui_do_not_leave_config(self):
        for no_gui, message in ((True, "Aqua"), (False, "Bootstrap failed")):
            self.no_gui, self.bootstrap_error = no_gui, not no_gui
            code, out = self.invoke("install")
            self.assertNotEqual(code, 0)
            self.assertIn(message, out)
            self.assertFalse(self.plist.exists())

    def test_bootstrap_failure_does_not_unload_a_job_registered_by_another_manager(self):
        foreign = self.home / "foreign.plist"
        foreign.write_bytes(b"external configuration")
        self.bootstrap_error = True

        def register_foreign_job(*args):
            result = self.launchctl(*args)
            if args[0] == "bootstrap":
                self.job_path = str(foreign)
            return result

        with patch.object(service, "_launchctl", side_effect=register_foreign_job):
            code, output = self.invoke("install")
        self.assertNotEqual(code, 0)
        self.assertIn("Bootstrap failed", output)
        self.assertIn("different or unknown path", output)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.job_path, str(foreign))
        self.assertNotIn("bootout", [args[0] for args in self.calls])
        self.assertEqual(foreign.read_bytes(), b"external configuration")

    def test_bootstrap_timeout_after_acceptance_waits_for_our_job_to_unload(self):
        self.bootstrap_timeout = True
        self.defer_bootout(0)
        code, output = self.invoke("install")
        self.assertNotEqual(code, 0)
        self.assertIn("timed out after 15", output)
        self.assertFalse(self.plist.exists())
        self.assertIsNone(self.job_path)
        self.guard.assert_not_called()
        self.recover.assert_not_called()

    def test_bootstrap_timeout_with_failed_bootout_advises_fresh_login(self):
        self.bootstrap_timeout = self.bootout_error = True
        code, output = self.invoke("install")
        self.assertNotEqual(code, 0)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.job_path, str(self.plist))
        self.assertIn("timed out after 15", output)
        self.assertIn("Boot-out failed", output)
        self.assertRegex(output.lower(), r"(?s)log out.*log (?:back )?in.*retry")

        self.calls.clear()
        self.pid = os.getpid()
        with patch.dict(os.environ, _CLI_AGENT):
            self.assertNotEqual(self.invoke("run")[0], 0)
        self.assertNotEqual(self.invoke("install")[0], 0)
        self.assertNotEqual(self.invoke("uninstall")[0], 0)
        self.assertNotIn("bootout", [call[0] for call in self.calls])
        self.assertFalse(self.plist.exists())

        self.job_path = self.pid = None  # Logging out clears the old GUI job.
        self.bootstrap_timeout = self.bootout_error = False
        code, output = self.invoke("install")
        self.assertEqual(code, 0, output)
        self.assertTrue(self.plist.exists())
        self.assertEqual(self.job_path, str(self.plist))
        self.guard.assert_not_called()
        self.recover.assert_not_called()

    def test_install_refuses_log_symlink_without_touching_target(self):
        log = self.home / "Library/Logs/tamper-lock.log"
        log.parent.mkdir(parents=True)
        target = self.home / "user-file"
        target.write_text("original")
        log.symlink_to(target)
        self.assertNotEqual(self.invoke("install")[0], 0)
        self.assertTrue(log.is_symlink())
        self.assertEqual(target.read_text(), "original")
        self.assertFalse(self.plist.exists())

    def test_failed_power_cleanup_does_not_reenable_service_at_login(self):
        self.assertEqual(self.invoke("install")[0], 0)
        self.recover.side_effect = OSError("Could not restore lid sleep")
        code, output = self.invoke("uninstall")
        self.assertNotEqual(code, 0)
        self.assertIn("Could not restore lid sleep", output)
        self.assertFalse(self.plist.exists())
        self.assertIsNone(self.job_path)

    def test_uninstall_request_is_visible_to_running_cli_agent_until_bootout_finishes(self):
        self.assertEqual(self.invoke("install")[0], 0)
        self.pid = os.getpid()
        with patch.dict(os.environ, _CLI_AGENT):
            self.assertEqual(self.invoke("run")[0], 0)
            requested = self.guard.call_args.kwargs["uninstall_requested"]
            self.assertFalse(requested())

            def observe_request(*args):
                if args[0] == "bootout":
                    self.assertTrue(requested())
                return self.launchctl(*args)

            service._launchctl.side_effect = observe_request
            self.bootout_error = True
            self.assertNotEqual(self.invoke("uninstall")[0], 0)
            self.assertFalse(requested())  # A failed bootout must not change later restarts.
            self.bootout_error = False
            self.assertEqual(self.invoke("uninstall")[0], 0)
            self.assertFalse(requested())

    def defer_bootout(self, returncode):
        polls_remaining = 2
        stopping = False

        def async_bootout(*args):
            nonlocal stopping, polls_remaining
            if args[0] == "bootout":
                stopping = True
                if returncode is None:
                    raise subprocess.TimeoutExpired(args, 15)
                return subprocess.CompletedProcess(args, returncode, "", "Stopping")
            if stopping and args[0] == "print":
                if polls_remaining == 0:
                    self.job_path = self.pid = None
                else:
                    polls_remaining -= 1
                    self.recover.assert_not_called()
            return self.launchctl(*args)

        self.enterContext(patch.object(service, "_launchctl", side_effect=async_bootout))
        self.enterContext(patch.object(time, "sleep"))

    def assert_async_bootout(self, returncode):
        self.assertEqual(self.invoke("install")[0], 0)
        self.pid = 123
        self.defer_bootout(returncode)
        code, output = self.invoke("uninstall")
        self.assertEqual(code, 0, output)
        self.assertIsNone(self.job_path)
        self.assertFalse(self.plist.exists())
        self.recover.assert_called_once()

    def test_uninstall_waits_after_successful_bootout(self):
        self.assert_async_bootout(0)

    def test_uninstall_waits_after_bootout_reports_in_progress(self):
        self.assert_async_bootout(errno.EINPROGRESS)

    def test_uninstall_waits_after_bootout_command_times_out(self):
        self.assert_async_bootout(None)

    def test_uninstall_timeout_keeps_config_and_advises_retry(self):
        self.assertEqual(self.invoke("install")[0], 0)

        def blocked_bootout(*args):
            if args[0] == "bootout":
                return subprocess.CompletedProcess(args, errno.EINPROGRESS, "", "Stopping")
            return self.launchctl(*args)

        with (
            patch.object(service, "_launchctl", side_effect=blocked_bootout),
            patch.object(time, "monotonic", side_effect=(0, 30)),
        ):
            code, output = self.invoke("uninstall")
        self.assertNotEqual(code, 0)
        self.assertIn("rerun uninstall", output)
        self.assertTrue(self.plist.exists())
        self.recover.assert_not_called()

    def test_uninstall_stops_before_cleanup_and_preserves_log(self):
        self.assertEqual(self.invoke("install")[0], 0)
        log = self.home / "Library/Logs/tamper-lock.log"
        log.write_text("old log")
        self.bootout_error = True
        self.assertNotEqual(self.invoke("uninstall")[0], 0)
        self.assertTrue(self.plist.exists())
        self.recover.assert_not_called()
        self.bootout_error = False
        self.assertEqual(self.invoke("uninstall")[0], 0)
        self.recover.assert_called_once_with()
        self.assertIsNone(self.job_path)
        self.assertFalse(self.plist.exists())
        self.assertEqual(log.read_text(), "old log")
        self.assertEqual(self.invoke("uninstall")[0], 0)
        self.recover.assert_called_once()
