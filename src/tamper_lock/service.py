"""Per-user LaunchAgent ownership and the shared live-guard lock."""

import errno
import fcntl
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

from . import guard, hardware

__all__ = [
    "Service",
    "ServiceError",
    "check_persistent_python",
    "is_cli_agent",
    "live_guard",
    "require_console",
]

_LABEL = "org.nixos.tamper-lock"
_LIVE_LOCK = Path(f"/Users/Shared/.{_LABEL}.lock")
_SYSTEM_AGENTS = (Path("/Library/LaunchAgents"), Path("/System/Library/LaunchAgents"))
_OWNER_KEY = "TAMPER_LOCK_OWNER"
_OWNER = "tamper-lock-cli-v1"


class ServiceError(RuntimeError):
    """An operation could not be completed safely."""


@dataclass(frozen=True)
class _Job:
    path: Path | None
    pid: int | None


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/launchctl", *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def require_console() -> None:
    if not hardware.is_console_user():
        raise ServiceError("Use the local console account; switch to it on the Mac first")


def is_cli_agent() -> bool:
    return os.environ.get(_OWNER_KEY) == _OWNER


@contextmanager
def live_guard(*, wait: bool = False, read_only: bool = False) -> Generator[None]:
    # The sticky directory gives all users the same inode without granting write access
    # to someone else's file. Never unlink it, including during uninstall.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    created = not read_only
    try:
        fd = os.open(_LIVE_LOCK, flags | (os.O_CREAT | os.O_EXCL if created else 0), 0o644)
    except FileExistsError:
        created = False
        fd = os.open(_LIVE_LOCK, flags)
    try:
        if created:
            os.fchmod(fd, 0o644)  # Keep it readable across users even with umask 077.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ServiceError(f"Not a regular lock file: {_LIVE_LOCK}")
        deadline = time.monotonic() + (25 if wait else 0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ServiceError(
                        "Another live guard or service operation holds the lock"
                    ) from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


class Service:
    def __init__(self) -> None:
        self.home = Path.home()
        self.plist = self.home / "Library/LaunchAgents/tamper-lock.plist"
        self.log = self.home / "Library/Logs/tamper-lock.log"
        self.domain = f"gui/{os.geteuid()}"
        self.target = f"{self.domain}/{_LABEL}"

    def _configured(self) -> bool:
        if not os.path.lexists(self.plist):
            return False
        if not self.plist.is_symlink() and self.plist.is_file():
            try:
                record = plistlib.loads(self.plist.read_bytes())
                if (
                    isinstance(record, dict)
                    and record.get("Label") == _LABEL
                    and isinstance(marker := record.get("EnvironmentVariables"), dict)
                    and marker.get(_OWNER_KEY) == _OWNER
                ):
                    return True
            except (ValueError, ExpatError, OverflowError):
                pass
        raise ServiceError(f"Not managed by this CLI: {self.plist}")

    def _external(self) -> Path | None:
        for directory in (self.plist.parent, *_SYSTEM_AGENTS):
            path = directory / f"{_LABEL}.plist"
            if os.path.lexists(path):
                return path
        return None

    def _job(self, *, require_gui: bool = False) -> _Job | None:
        result = _launchctl("print", self.target)
        if result.returncode:
            if "Could not find service" in result.stderr:
                return None
            if "Could not find domain" in result.stderr:
                if require_gui:
                    raise ServiceError("An Aqua login session is required; log in to the Mac first")
                return None
            raise ServiceError(
                result.stderr.strip() or f"launchctl print exited {result.returncode}"
            )
        path = re.search(r"^\tpath = (.+)$", result.stdout, re.MULTILINE)
        pid = re.search(r"^\tpid = ([1-9][0-9]*)$", result.stdout, re.MULTILINE)
        return _Job(Path(path[1]) if path else None, int(pid[1]) if pid else None)

    def managed_run(self) -> bool:
        job = self._job(require_gui=True)
        managed = job is not None and job.pid == os.getpid()
        if is_cli_agent() and (
            job is None or not managed or not self._owns(job) or not self._configured()
        ):
            raise ServiceError("The CLI-owned job is missing its configuration; no guard started")
        if managed:
            return True  # Both launchd owners restart on SIGTERM; do not clear lid override on AC.
        if job or self._external() or self._configured():
            raise ServiceError(f"{_LABEL} is already configured or loaded; use its service manager")
        return False

    @contextmanager
    def _configuration_fd(self) -> Generator[int]:
        fd = os.open(self.plist, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ServiceError(f"Not a regular configuration file: {self.plist}")
            yield fd
        finally:
            os.close(fd)

    def uninstall_requested(self) -> bool:
        # A CLI uninstall holds an exclusive flock on the plist for as long as it is active.
        if not is_cli_agent():
            return False
        try:
            with self._configuration_fd() as fd:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except (OSError, ServiceError):
            pass
        return False

    def _owns(self, job: _Job) -> bool:
        return (
            job.path is not None
            and job.path.parent.resolve() / job.path.name
            == self.plist.parent.resolve() / self.plist.name
        )

    def status(self) -> str:
        job = self._job()
        try:
            owned = self._configured()
        except ServiceError:
            owned = False
            configuration = f"Unrecognized configuration: {self.plist}"
        else:
            configuration = f"Configured: {self.plist}" if owned else "Not configured by this CLI"
        external = self._external()
        if external:
            configuration += f"; externally configured: {external}"
        if not job:
            return f"{configuration}; not loaded."
        origin = "CLI service" if owned and self._owns(job) else "external service"
        state = f"running (PID {job.pid})" if job.pid else "loaded, not running"
        return f"{configuration}; {origin} {state}. Input Monitoring is not verified."

    def install(self, arguments: list[str]) -> None:
        with live_guard():
            require_console()
            if self._job(require_gui=True) or self._external() or self._configured():
                raise ServiceError(f"{_LABEL} already configured or loaded; no changes made")
            if self.log.is_symlink() or (os.path.lexists(self.log) and not self.log.is_file()):
                raise ServiceError(f"Not a regular log file: {self.log}")
            self.plist.parent.mkdir(parents=True, exist_ok=True)
            self.log.parent.mkdir(parents=True, exist_ok=True)
            record = plistlib.dumps(
                {
                    "Label": _LABEL,
                    "LimitLoadToSessionType": "Aqua",
                    "RunAtLoad": True,
                    "KeepAlive": True,
                    "ThrottleInterval": 5,
                    "ProcessType": "Interactive",
                    "ProgramArguments": [
                        sys.executable,
                        "-I",
                        "-m",
                        "tamper_lock",
                        "run",
                        *arguments,
                    ],
                    "StandardErrorPath": str(self.log),
                    "EnvironmentVariables": {
                        _OWNER_KEY: _OWNER,
                        "HOME": str(self.home),
                    },
                }
            )
            # Publish a complete file exclusively; neither partial writes nor another file at
            # the destination should be picked up as a job at the next login.
            with tempfile.NamedTemporaryFile(dir=self.plist.parent) as pending:
                pending.write(record)
                pending.flush()
                os.link(pending.name, self.plist)
                try:
                    result = _launchctl("bootstrap", self.domain, str(self.plist))
                    if result.returncode:
                        raise ServiceError(
                            result.stderr.strip() or f"bootstrap exited {result.returncode}"
                        )
                except BaseException as bootstrap_error:
                    self.plist.unlink()
                    # bootstrap can time out or be interrupted after launchd accepted it.
                    # A child cannot enter the live guard after its plist vanished.
                    try:
                        if (job := self._job()) is not None:
                            if not self._owns(job):
                                raise ServiceError(
                                    "launchd reports a job with a different or unknown path"
                                )
                            self._unload(timeout_message="Timed out waiting for install rollback")
                    except (OSError, ServiceError, subprocess.SubprocessError) as rollback_error:
                        raise ServiceError(
                            f"{bootstrap_error}\n"
                            f"Could not confirm launchd job removal: {rollback_error}\n"
                            "Save your work, fully log out of this account (do not just switch users), "
                            "then log back in and retry tamper-lock install."
                        ) from bootstrap_error
                    raise

    def uninstall(self) -> bool:
        owned = self._configured()
        job = self._job()
        if self._external() or (job and (not owned or not self._owns(job))):
            raise ServiceError(f"{_LABEL} belongs to another manager; no changes made")
        if not owned:
            return False
        require_console()
        with self._configuration_fd() as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServiceError("Another uninstall is in progress") from None
            if job:
                self._unload(
                    timeout_message="Timed out waiting for launchd; keep the lid open and rerun uninstall"
                )
            with live_guard(wait=True):
                if self._job() or self._external():
                    raise ServiceError(
                        f"{_LABEL} was loaded or configured during removal; no recovery attempted"
                    )
                require_console()
                if self._configured():
                    self.plist.unlink()  # A failed cleanup must not reactivate it at next login.
                    guard.restore_after_uninstall()
        return True

    def _unload(self, *, timeout_message: str) -> None:
        try:
            result = _launchctl("bootout", self.target)
        except subprocess.TimeoutExpired:
            pass  # launchd may have accepted the request before the client timed out.
        else:
            if result.returncode not in (0, errno.EINPROGRESS):
                raise ServiceError(result.stderr.strip() or f"bootout exited {result.returncode}")
        # Even a successful bootout can return while launchd is still removing the job.
        deadline = time.monotonic() + 25
        while self._job() is not None:
            if time.monotonic() >= deadline:
                raise ServiceError(timeout_message)
            time.sleep(0.2)


def check_persistent_python() -> None:
    # Reject common temporary and uv/pipx tool-cache locations, without resolving the venv's python symlink.
    interpreter = Path(sys.executable)
    directory = interpreter.parent.resolve()
    temporary = (
        Path(tempfile.gettempdir()).resolve(),
        Path("/tmp").resolve(),
        Path("/var/folders").resolve(),
    )
    if (
        not interpreter.is_absolute()
        or any(directory.is_relative_to(root) for root in temporary)
        or any(part in (".cache", "Caches", "uv-cache") for part in directory.parts)
    ):
        raise ServiceError(
            "Install from a persistent Python environment, not a temporary or cached tool"
        )
    result = subprocess.run(
        [str(interpreter), "-I", "-c", "import tamper_lock; print(tamper_lock.__file__)"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode or Path(result.stdout.strip()).resolve() != Path(
        __file__
    ).resolve().with_name("__init__.py"):
        raise ServiceError(
            "Install the package into the persistent Python environment before installing the service"
        )
