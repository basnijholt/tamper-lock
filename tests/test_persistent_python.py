"""Check the interpreter a LaunchAgent will use outside the current shell."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tamper_lock
from tamper_lock import service


class PersistentPythonTests(unittest.TestCase):
    _interpreter = "/opt/tamper lock/.venv/bin/python"
    _package = Path(tamper_lock.__file__).resolve()

    def test_relative_temporary_and_cached_interpreters_are_rejected_without_running(self):
        with (
            patch.object(tempfile, "gettempdir", return_value="/test-scratch"),
            patch.object(subprocess, "run") as run,
        ):
            for executable in (
                "venv/bin/python",
                "/test-scratch/tool/bin/python",
                "/tmp/venv/bin/python",
                "/var/folders/disposable/venv/bin/python",
                "/opt/.cache/uv/tool/bin/python",
                "/opt/Library/Caches/pipx/tool/bin/python",
                "/opt/uv-cache/tool/bin/python",
            ):
                with (
                    self.subTest(executable=executable),
                    patch.object(sys, "executable", executable),
                    self.assertRaisesRegex(service.ServiceError, "not a temporary or cached tool"),
                ):
                    service.check_persistent_python()
            run.assert_not_called()

    def test_isolated_import_must_succeed_and_locate_the_same_package(self):
        for status, package in ((1, self._package), (0, "/opt/elsewhere/tamper_lock/__init__.py")):
            result = subprocess.CompletedProcess([], status, stdout=f"{package}\n")
            with (
                self.subTest(status=status, package=package),
                patch.object(sys, "executable", self._interpreter),
                patch.object(subprocess, "run", return_value=result),
                self.assertRaisesRegex(service.ServiceError, "Install the package"),
            ):
                service.check_persistent_python()

    def test_isolated_import_uses_the_venv_symlink_not_the_base_python(self):
        venv_python = Path(self._interpreter)
        base_python = Path("/opt/python/bin/python3")
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == venv_python:
                return base_python
            return real_resolve(path, *args, **kwargs)

        result = subprocess.CompletedProcess([], 0, stdout=f"{self._package}\n")
        with (
            patch.object(sys, "executable", self._interpreter),
            patch.object(Path, "resolve", new=resolve),
            patch.object(subprocess, "run", return_value=result) as run,
        ):
            service.check_persistent_python()
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:3], [self._interpreter, "-I", "-c"])
        self.assertIn("import tamper_lock", command[3])
