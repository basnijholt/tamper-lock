"""Lock and hold the session on hardware changes or physical input."""

import ctypes
import logging
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from threading import Thread

from . import ddc, hardware
from .ddc import launch_ddc as _launch_ddc

__all__ = ["PhysicalIdle", "Settings", "StopMode", "restore_after_uninstall"]

_RESTART_WAKE_TIMEOUT = 4  # Allow for the helper's 2s display lookup and first wake attempt.
_AC_RELEASE_RETRY_SECONDS = 5


class StopMode(Enum):
    """Choose lid restoration and Dell wake ownership at shutdown."""

    PERMANENT = auto()
    RESTART = auto()
    UNINSTALL = auto()  # The stopping agent leaves Dell recovery to the uninstaller.


@dataclass(frozen=True)
class Settings:
    idle_seconds: int = 600
    battery_grace_seconds: int = 120
    dell_standby: bool = False


def _idle_thresholds(elapsed: float, seconds: int, *, allow_hold: bool) -> tuple[bool, bool]:
    """Return whether a sweep is due and whether the full idle threshold has passed."""
    full_idle = elapsed >= seconds
    # When we can hold off auto-lock, start sampling early enough to acquire the hold.
    return (elapsed * 2 >= seconds if allow_hold else full_idle), full_idle


def _sampled_display_count_on_ac(sample: hardware.HardwareState | None) -> int | None:
    """An unknown display list or unconfirmed AC cannot qualify either kind of hold."""
    if sample is None or not sample.ac_connected or sample.external_displays is None:
        return None
    return len(sample.external_displays)


def _lock_screen() -> None:
    login = "/System/Library/PrivateFrameworks/login.framework/Versions/Current/login"
    try:
        lock = ctypes.CDLL(login).SACLockScreenImmediate
        lock.argtypes = ()
        lock.restype = None
        lock()
    except (OSError, AttributeError, ctypes.ArgumentError) as exc:
        logging.warning("Screen lock unavailable (%s); putting the display to sleep", exc)
        try:
            subprocess.run(["/usr/bin/pmset", "displaysleepnow"], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            logging.error("Could not put the display to sleep: %s", exc)


class _HardwareSample(Thread):
    """One read-only sample; the HID loop owns the baseline and all lock decisions."""

    def __init__(self, started: float) -> None:
        super().__init__(daemon=True)
        self.started = started
        self.outdated = False  # Only the loop thread invalidates samples.
        self.state: hardware.HardwareState | None = None

    def run(self) -> None:
        self.state = hardware.read_hardware_state()


_kIOPMAssertionTypePreventUserIdleDisplaySleep = b"PreventUserIdleDisplaySleep"
_kIOPMAssertionTypePreventSystemSleep = b"PreventSystemSleep"
_kIOPMAssertionLevelOn = 255


def _create_assertion(assertion_type: bytes, name: bytes) -> Callable[[], None]:
    ptr, uint, status = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    iokit, cf = ctypes.CDLL(hardware.IOKIT), ctypes.CDLL(hardware.CORE_FOUNDATION)
    release_string = hardware.bind(cf, "CFRelease", None, ptr)
    create = hardware.bind(
        iokit, "IOPMAssertionCreateWithName", status, ptr, uint, ptr, ctypes.POINTER(uint)
    )
    release = hardware.bind(iokit, "IOPMAssertionRelease", status, uint)
    with ExitStack() as strings:
        refs = []
        for text in (assertion_type, name):
            refs.append(hardware.create_cf_string(cf, text))
            strings.callback(release_string, refs[-1])
        type_ref, name_ref = refs
        assertion = uint()
        hardware.checked_call(
            create, type_ref, _kIOPMAssertionLevelOn, name_ref, ctypes.byref(assertion)
        )
    return partial(hardware.checked_call, release, assertion.value)


def _video_wake_lock() -> bool | None:
    """Report whether an app has a Video Wake Lock, or None if the check fails."""
    try:
        # Keep a stuck check short enough for the running hardware sample to stay usable.
        output = subprocess.check_output(
            ["/usr/bin/pmset", "-g", "assertions"],
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return b'named: "Video Wake Lock"' in output


class _DisplayHold:
    """Keep the idle session usable by agents without lighting the panels."""

    def __init__(
        self,
        *,
        dry_run: bool,
        lock: Callable[[], None],
        dell_standby: bool = False,
    ) -> None:
        self.dry_run, self.dell_standby = dry_run, dell_standby
        self.lock = lock
        self.last_confirmation: float | None = None
        self.failed = self.brightness_checked = False
        self.cleanup = ExitStack()
        self.ddc_job: tuple[str, subprocess.Popen] | None = None
        self.probed: bool | None = None
        self.next_unlisted_wake: float | None = 0.0  # None after a nonzero or unknown count.
        self.dimmed: float | None = None

    def acquire(self) -> None:
        uint, status = ctypes.c_uint32, ctypes.c_int
        self.cg = ctypes.CDLL(hardware.CORE_GRAPHICS)
        display = ctypes.CDLL(
            "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"
        )
        self.get_brightness = hardware.bind(
            display, "DisplayServicesGetBrightness", status, uint, ctypes.POINTER(ctypes.c_float)
        )
        self.set_brightness = hardware.bind(
            display, "DisplayServicesSetBrightness", status, uint, ctypes.c_float
        )
        self.cleanup.callback(
            _create_assertion(_kIOPMAssertionTypePreventUserIdleDisplaySleep, b"Physical idle lock")
        )

    def dim(self, *, restore: bool = False, closed: bool = False) -> None:
        display_id = next(iter(hardware.online_displays(self.cg, builtin=True) or ()), None)
        if display_id is None:
            return
        if restore:
            hardware.checked_call(self.set_brightness, display_id, self.dimmed)
            self.dimmed = None
        else:
            brightness = ctypes.c_float()
            hardware.checked_call(self.get_brightness, display_id, ctypes.byref(brightness))
            self.dimmed = brightness.value or (0.5 if closed else None)
            if brightness.value:
                hardware.checked_call(self.set_brightness, display_id, 0.0)

    def poll(self, now: float, *, confirmed: bool, dim_due: bool, closed: bool = False) -> None:
        try:
            if self.last_confirmation is None:
                self.release()
                if not confirmed or self.failed:
                    return
                if not self.dry_run:
                    self.acquire()
                logging.info("%s auto-lock", "Would hold off" if self.dry_run else "Holding off")
            if confirmed:
                self.last_confirmation = now
            if self.last_confirmation is not None and now - self.last_confirmation > 10:
                self.release()
            elif dim_due and not self.dry_run:
                if not self.brightness_checked:
                    if (self.probed and not confirmed) or (
                        (not closed or self.probed) and _video_wake_lock() is not False
                    ):
                        return
                    if self.probed and not self.start_ddc("standby"):
                        return
                    self.brightness_checked = True
                if self.dimmed is None and not (closed and self.probed):
                    # The built-in panel can be missing from one display list.
                    self.dim(closed=closed)
        except hardware.API_ERRORS as exc:
            self.release(error=exc)

    def lock_if_owed(self) -> int:
        """Lock unless the session has locked since the external display went dark; zero means that display is awake."""
        owed = ddc.wake_obligation()
        if owed == ddc.WAKE_AND_LOCK:
            self.lock()
        return owed

    def release(self, *, error: Exception | None = None) -> None:
        if self.dimmed is not None or (self.probed and self.brightness_checked):
            with suppress(OSError):
                self.lock_if_owed()  # Before the built-in panel lights up.
        if self.dimmed is not None:
            # The built-in panel can disappear during a lid transition.
            with suppress(*hardware.API_ERRORS):
                self.dim(restore=True)
        try:
            self.cleanup.close()
        except hardware.API_ERRORS as exc:
            error = error or exc
        if error is not None:
            logging.warning("Auto-lock hold unavailable: %s", error)
            self.failed = True
        if self.last_confirmation is not None:
            logging.info("%s auto-lock hold", "Would end" if self.dry_run else "Ending")
        self.last_confirmation, self.brightness_checked = None, False

    def start_ddc(self, op: str) -> bool:
        if self.dry_run or self.ddc_job is not None:
            return False
        if (child := _launch_ddc(op)) is None:
            return False
        self.ddc_job = op, child
        return True

    def poll_ddc(self, external: int | None, *, single: bool = False) -> None:
        if self.dry_run:
            return
        now = time.monotonic()
        retry_at = now + ddc.WAKE_SECONDS
        # Try at startup, but wait after a disconnect before looking for an unlisted display.
        if external != 0:
            self.next_unlisted_wake = None
        elif self.next_unlisted_wake is None:
            self.next_unlisted_wake = retry_at
        if self.ddc_job is not None:
            op, child = self.ddc_job
            result = child.poll()
            if result is None:
                return
            self.ddc_job = None
            if result and op != "wake":  # A wake can fail on every poll while no display answers.
                logging.warning("External display %s failed (exit status %d)", op, result)
            if (op == "probe" and self.probed is False) or (
                op == "standby" and result and self.probed
            ):
                self.release()
                self.probed = not result
        with suppress(OSError):
            if not (self.probed and self.brightness_checked) and (
                self.next_unlisted_wake is None or now >= self.next_unlisted_wake
            ):
                if external == 0:
                    self.next_unlisted_wake = retry_at
                if self.lock_if_owed():
                    self.start_ddc("wake")
        with suppress(OSError):
            if (
                self.dell_standby
                and single
                and self.probed is None
                and not self.failed
                and self.start_ddc("probe")
            ):
                self.probed = False

    def cancel_ddc(self) -> None:
        if self.ddc_job is not None:
            _, child = self.ddc_job
            self.ddc_job = None
            ddc.stop_child(child)


class PhysicalIdle:
    def __init__(self, *, dry_run: bool, settings: Settings = Settings()) -> None:
        self.dry_run, self.settings = dry_run, settings
        self.last_input, self.was_locked = time.monotonic(), False
        self.hardware: hardware.HardwareState | None = None
        self.sample: _HardwareSample | None = None
        self.hold = _DisplayHold(
            dry_run=dry_run,
            dell_standby=settings.dell_standby,
            lock=lambda: self._lock_for_hardware(time.monotonic(), "waking the external display"),
        )
        self.lid: hardware.LidControl | None = None
        self.closed_unattended = False  # An unlocked session to secure on opening the lid.
        self.battery_since: float | None = None
        self._ac_release: Callable[[], None] | None = None
        self._ac_create_failed = False
        self._ac_release_retry_at: float | None = None

    def _release_ac_hold(self, *, stopping: bool = False) -> None:
        if self._ac_release is None:
            return
        now, retry_at = time.monotonic(), self._ac_release_retry_at
        if not stopping and retry_at is not None and now < retry_at:
            return
        try:
            self._ac_release()
        except hardware.API_ERRORS as exc:
            if retry_at is None or stopping:
                logging.warning("Could not release AC system sleep hold: %s", exc)
            self._ac_release_retry_at = now + _AC_RELEASE_RETRY_SECONDS
        else:
            self._ac_release = self._ac_release_retry_at = None

    def _allow_lid_sleep(
        self, lid: hardware.LidControl, reason: str, *, closed: bool | None
    ) -> bool:
        """Lock a closed session first: the Mac sleeps next, and can reopen without a password for five minutes."""
        locking = lid.awake is not False and closed is not False and not self.was_locked
        if locking:
            self._lock_for_hardware(time.monotonic(), reason)
        if closed is not False or self.hold.probed:
            self.hold.release()  # No later poll is guaranteed before the Mac sleeps.
        self.hold.probed = None  # Also discards a probe that is still running.
        if lid.awake is not False:
            lid.set_awake(False)
        return locking

    def on_console(self) -> bool:
        return self.dry_run or hardware.is_console_user()

    def stop(self, mode: StopMode) -> None:
        with ExitStack() as cleanup:
            if mode is StopMode.PERMANENT and not self.dry_run:
                cleanup.callback(self._restore_wake)
            try:
                self.hold.cancel_ddc()
                # A managed stop should not start another wake unless the old helper is gone.
                if mode is StopMode.RESTART and not self.dry_run:
                    cleanup.callback(self._restore_wake, timeout=_RESTART_WAKE_TIMEOUT)
            finally:
                try:
                    self._restore_lid_and_hold(permanent=mode is not StopMode.RESTART)
                finally:
                    self._release_ac_hold(stopping=True)

    def _restore_wake(self, *, timeout: float | None = None) -> None:
        if self.on_console():
            try:
                if self.hold.lock_if_owed():
                    ddc.complete_wake(timeout=timeout)
            except (OSError, subprocess.SubprocessError) as exc:
                if timeout is None:
                    raise OSError(f"Dell wake recovery failed: {exc}") from exc
                logging.warning("Dell wake recovery failed: %s", exc)

    def _restore_lid_and_hold(self, *, permanent: bool) -> None:
        self._check_console()  # Record any native lock before display cleanup.
        lid = self.lid if self.lid is not None and self.lid.has_lid else None
        try:
            if self.on_console() and lid is not None and (permanent or not lid.on_ac()):
                closed = None
                with suppress(*hardware.API_ERRORS):
                    closed = lid.closed()
                self._allow_lid_sleep(lid, "lid sleep control stopping", closed=closed)
        finally:
            try:
                self.hold.release()
            finally:
                # On Fast User Switching, restore the hardware without consuming wake debt.
                if not self.on_console() and lid is not None and lid.awake is not False:
                    lid.set_awake(False)

    def _note_lock(self) -> None:
        """Do not lock again on lid open or before the wake: the user may authenticate before the next check."""
        self.closed_unattended = False
        with suppress(OSError):
            if not self.dry_run:
                ddc.note_session_locked()

    def _check_console(self) -> bool | None:
        locked = hardware.read_screen_locked()
        if locked is None or not self.on_console():
            return None
        if locked:
            self._note_lock()
        was_locked, self.was_locked = self.was_locked, locked
        if was_locked and not locked:
            # Authentication (including Touch ID) may not deliver a HID value.
            self.last_input = time.monotonic()
        return not (was_locked or locked)

    def input(self) -> None:
        now = time.monotonic()
        elapsed = now - self.last_input
        self.last_input = now  # Consume the idle interval before checking or locking.
        self.invalidate_hardware()
        if elapsed >= self.settings.idle_seconds and self._check_console():
            self._request_lock("physical input resumed after idle")

    def invalidate_hardware(self, *, keep_baseline: bool = False) -> None:
        if self.sample is not None:
            self.sample.outdated = True
        if not keep_baseline:
            self.hardware = None

    def poll_hardware(self, *, allow_hold: bool) -> None:
        unlocked = self._check_console()  # Keep noticing native lock/unlock without HID input.
        if not self.on_console():
            self._release_ac_hold()
            return
        now = time.monotonic()
        external = closed = None
        elapsed = now - self.last_input
        if self.lid:
            count = self.lid.external_count()
            external = count or 0  # Preserve the existing lid and Dell fallback for a failed read.
            if self.lid.has_lid:
                closed = self.lid.closed()
                if self._poll_lid(self.lid, now, closed=closed, external=count):
                    self.hold.poll_ddc(external)
                    return
        sweep_due, full_idle = _idle_thresholds(
            elapsed, self.settings.idle_seconds, allow_hold=allow_hold
        )
        sweeping = unlocked is True and sweep_due
        if not sweeping:
            # An unreadable console pauses polling and retires the sweep, but is not a lock.
            self.invalidate_hardware(keep_baseline=unlocked is None)
        curr, stopped, displays_changed = self._poll_sample(
            now, sweeping=sweeping, full_idle=full_idle
        )

        if stopped or displays_changed or self.was_locked or external != 1 or not sweep_due:
            if self.hold.probed:
                if external not in (None, 1) and not stopped and unlocked and full_idle:
                    self._lock_for_hardware(
                        now,
                        "external display attached" if external else "external display detached",
                    )
                self.hold.release()
            self.hold.probed = None
        sampled_count = _sampled_display_count_on_ac(curr)
        single = (
            sweeping
            and not stopped
            and allow_hold
            and external == 1
            and self.lid is not None
            and self.lid.awake is not False
            and sampled_count == 1
        )
        self.hold.poll_ddc(external, single=single)

        # Keep the undocked restore on the next poll, behind the lock screen.
        if stopped or (closed and not external) or self.closed_unattended:
            return
        if not (allow_hold and sweep_due) or self.was_locked:
            self.hold.release()
            return
        undocked = (
            not closed and sampled_count == 0 and curr is not None and curr.lid_closed is False
        )
        self.hold.poll(
            now,
            confirmed=(single and self.hold.probed is True) or undocked,
            dim_due=full_idle,
            closed=closed is True,
        )

    def _poll_sample(
        self, now: float, *, sweeping: bool, full_idle: bool
    ) -> tuple[hardware.HardwareState | None, bool, bool]:
        curr = self._take_usable_sample(now)
        # Compare display IDs before applying a sample replaces the baseline.
        displays = curr.external_displays if curr is not None else None
        known_displays = self.hardware.external_displays if self.hardware is not None else None
        displays_changed = displays is not None and known_displays not in (None, displays)
        stopped = curr is not None and self._apply_sample(curr, now, full_idle)
        # Start the next hardware read before the playback check, which blocks this loop.
        if sweeping and not stopped and self.sample is None:
            self.sample = _HardwareSample(now)
            self.sample.start()
        return curr, stopped, displays_changed

    def _poll_lid(
        self, lid: hardware.LidControl, now: float, *, closed: bool | None, external: int | None
    ) -> bool:
        """Follow the lid and power, returning True if this poll locked the session."""
        unlocked = not self.was_locked  # Keeps the last known state if the console is unreadable.
        on_ac, docked = lid.on_ac(), bool(external)
        opening = closed is False and self.closed_unattended
        if opening:
            self._lock_for_hardware(now, "lid opened")
        can_arm = (
            closed is True
            and external == 0
            and on_ac
            and not self.dry_run
            and not self._ac_create_failed
        )
        # Keep the CoreGraphics fallback for lid and Dell handling, not for the AC hold.
        attached = None
        if closed is not False and not docked and (can_arm or self._ac_release is not None):
            attached = lid.external_attached()
        if closed is False or docked or attached is True:
            self._release_ac_hold()
        if on_ac:
            self.battery_since = None
        elif self.battery_since is None:
            self.battery_since = now
        grace = (
            self.battery_since is not None
            and now - self.battery_since < self.settings.battery_grace_seconds
            and closed is not False
            and not docked
            and not self.hold.probed
            and lid.awake is True
        )
        if not on_ac and not grace:
            self.closed_unattended = False
            if (
                closed is False
                and self.hold.probed
                and unlocked
                and now - self.last_input >= self.settings.idle_seconds
            ):
                self._lock_for_hardware(now, "AC power disconnected")
                opening = True
            return self._allow_lid_sleep(lid, "AC power disconnected", closed=closed) or opening
        if closed is not None:
            self.closed_unattended = closed and unlocked and not docked
        if (self.closed_unattended or (closed and not docked)) and not self.hold.probed:
            self.hold.poll(now, confirmed=grace or closed is True, dim_due=True, closed=True)
        elif closed and not self.hold.probed:
            self.hold.release()
        # Repeat every poll: powerd shares this setting and clears it on wake.
        lid.set_awake(True)
        if can_arm and attached is False and self._ac_release is None:
            try:
                # macOS makes this inert on battery; keep it registered even after grace expires.
                self._ac_release = _create_assertion(
                    _kIOPMAssertionTypePreventSystemSleep, b"Closed lid AC recovery"
                )
            except hardware.API_ERRORS as exc:
                self._ac_create_failed = True
                logging.warning("AC system sleep hold unavailable: %s", exc)
        return opening

    def _take_usable_sample(self, now: float) -> hardware.HardwareState | None:
        if self.sample is None or self.sample.is_alive():
            return None
        sample, self.sample = self.sample, None
        curr = sample.state
        if curr is None or curr.screen_locked is None:
            return None
        # A real lock observation breaks continuity even if the sweep ran long.
        if curr.screen_locked is True:
            return curr
        if sample.outdated or now - sample.started > 2.0:
            return None
        return curr

    def _apply_sample(self, curr: hardware.HardwareState, now: float, full_idle: bool) -> bool:
        """Update the lock baseline and return True if this poll should stop."""
        if curr.screen_locked is True:
            self.was_locked = True
            self._note_lock()
            self.invalidate_hardware()
            return True
        self.hardware, reason = hardware.evaluate_transition(self.hardware, curr)
        if reason and full_idle:
            self._lock_for_hardware(now, reason)
            return True
        return False

    def _lock_for_hardware(self, now: float, reason: str) -> None:
        self.last_input = now  # Consume this interval before any returning input.
        self.invalidate_hardware()
        self._request_lock(reason)

    def _request_lock(self, reason: str) -> None:
        if not self.on_console():
            return
        logging.info("%s: %s", "Would lock" if self.dry_run else "Locking", reason)
        if not self.dry_run:
            _lock_screen()
        self._note_lock()


def restore_after_uninstall() -> None:
    """Finish recovery after launchd has removed the agent and released the guard."""
    idle = PhysicalIdle(dry_run=False)
    try:
        with ExitStack() as cleanup:
            cleanup.callback(idle.stop, StopMode.PERMANENT)
            idle.lid = hardware.LidControl(
                ctypes.CDLL(hardware.IOKIT), ctypes.CDLL(hardware.CORE_FOUNDATION), dry_run=False
            )
    except hardware.API_ERRORS as exc:
        raise OSError(f"Service removed, but hardware recovery failed: {exc}") from exc
    if not idle.on_console():
        raise OSError("Service removed, but the console user changed during hardware recovery")
