"""Read-only macOS snapshots and ctypes bindings."""

import ctypes
import logging
import os
import plistlib
import re
import subprocess
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from xml.parsers.expat import ExpatError

__all__ = [
    "API_ERRORS",
    "CORE_FOUNDATION",
    "CORE_GRAPHICS",
    "IOKIT",
    "MOUSE_KEYBOARD_USAGES",
    "HardwareState",
    "LidControl",
    "bind",
    "checked_call",
    "create_cf_string",
    "evaluate_transition",
    "external_display_ids",
    "is_console_user",
    "kHIDPage_GenericDesktop",
    "online_displays",
    "read_hardware_state",
    "read_screen_locked",
]

_ATTACHMENT_LABELS = {
    "external_displays": "external display",
    "external_inputs": "external keyboard or mouse",
    "thunderbolt_docks": "Thunderbolt dock",
}
IOKIT = "/System/Library/Frameworks/IOKit.framework/IOKit"
CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
API_ERRORS = (OSError, AttributeError, ctypes.ArgumentError, RuntimeError, ValueError)


@dataclass(frozen=True)
class HardwareState:
    # A fresh reading may have gaps; the remembered state carries forward the last known values.
    screen_locked: bool | None
    lid_closed: bool | None
    ac_connected: bool | None
    external_displays: frozenset[int] | None = field(default=None, repr=False)
    external_inputs: frozenset[int] | None = field(default=None, repr=False)
    thunderbolt_docks: frozenset[int] | None = field(default=None, repr=False)


def _read_ioreg(*args, timeout=5):
    try:
        output = subprocess.check_output(
            ["/usr/sbin/ioreg", *args, "-d", "1", "-a"],
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        # A successful class query may emit no plist at all when the class has no instances.
        return [] if not output and "-c" in args else plistlib.loads(output)
    except (OSError, subprocess.SubprocessError, ValueError, ExpatError):
        return None


def _parse_screen_locked(root) -> bool | None:
    users = root.get("IOConsoleUsers", []) if isinstance(root, dict) else None
    if not isinstance(users, list):
        return None
    for user in users:
        if isinstance(user, dict) and user.get("kCGSSessionOnConsoleKey"):
            return bool(user.get("CGSSessionScreenIsLocked", False))
    return True


def is_console_user() -> bool:
    """Whether this account currently owns the local macOS console."""
    try:
        uid = os.geteuid()
        return uid != 0 and os.stat("/dev/console").st_uid == uid
    except OSError:
        return False


def read_screen_locked() -> bool | None:
    return _parse_screen_locked(_read_ioreg("-n", "Root"))


def _parse_first_bool(entries, key: str) -> bool | None:
    if isinstance(entries, list) and entries and isinstance(entries[0], dict):
        value = entries[0].get(key)
        if isinstance(value, bool):
            return value
    return None


def _read_attachments(
    class_name: str, matches: Callable[[dict], bool], *, timeout=5
) -> frozenset[int] | None:
    entries = _read_ioreg("-r", "-c", class_name, timeout=timeout)
    if not isinstance(entries, list):
        return None
    attached = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        if matches(entry):
            entry_id = entry.get("IORegistryEntryID")
            if type(entry_id) is not int:
                return None
            attached.add(entry_id)
    return frozenset(attached)


kHIDPage_GenericDesktop = 0x01
_kHIDUsage_GD_Mouse = 0x02
_kHIDUsage_GD_Keyboard = 0x06
MOUSE_KEYBOARD_USAGES = (_kHIDUsage_GD_Mouse, _kHIDUsage_GD_Keyboard)


def _is_external_input(entry: dict) -> bool:
    if entry.get("Built-In") or entry.get("Transport") != "USB":
        return False
    if (
        entry.get("PrimaryUsagePage") == kHIDPage_GenericDesktop
        and entry.get("PrimaryUsage") in MOUSE_KEYBOARD_USAGES
    ):
        return True
    # Composite interfaces can advertise the device type in their usage pairs instead.
    pairs = entry.get("DeviceUsagePairs")
    return isinstance(pairs, list) and any(
        isinstance(pair, dict)
        and pair.get("DeviceUsagePage") == kHIDPage_GenericDesktop
        and pair.get("DeviceUsage") in MOUSE_KEYBOARD_USAGES
        for pair in pairs
    )


def _is_external_switch(entry: dict) -> bool:
    route = entry.get("Route String")
    return type(route) is int and route > 0  # Route zero is the host controller.


_DISPLAY_SERVICE = "DCPAVServiceProxy"
_DISPLAY_LOCATION = "Location"
_EXTERNAL_LOCATION = "External"


def external_display_ids(*, timeout=5) -> frozenset[int] | None:
    return _read_attachments(
        _DISPLAY_SERVICE,
        lambda entry: entry.get(_DISPLAY_LOCATION) == _EXTERNAL_LOCATION,
        timeout=timeout,
    )


def read_hardware_state() -> HardwareState:
    return HardwareState(
        lid_closed=_parse_first_bool(
            _read_ioreg("-r", "-k", "AppleClamshellState"), "AppleClamshellState"
        ),
        ac_connected=_parse_first_bool(
            _read_ioreg("-r", "-c", "AppleSmartBattery"), "ExternalConnected"
        ),
        external_displays=external_display_ids(),
        external_inputs=_read_attachments("IOHIDInterface", _is_external_input),
        thunderbolt_docks=_read_attachments("IOThunderboltSwitch", _is_external_switch),
        screen_locked=read_screen_locked(),
    )


def evaluate_transition(
    prev: HardwareState | None, curr: HardwareState
) -> tuple[HardwareState, str | None]:
    """Compare usable samples from an unlocked session."""
    if prev is None:
        return curr, None
    state = replace(prev, **{key: value for key, value in vars(curr).items() if value is not None})
    attachment_reason = detachment_reason = None
    for key, label in _ATTACHMENT_LABELS.items():
        before = getattr(prev, key)
        after = getattr(curr, key)
        if before is None or after is None:
            continue
        if after - before:
            attachment_reason = attachment_reason or f"{label} attached"
        elif before - after:
            detachment_reason = detachment_reason or f"{label} detached"
    if prev.lid_closed is True and curr.lid_closed is False:
        return state, "lid opened"
    # Lid control owns closed-lid AC loss; the hardware sweep can see it before powerd.
    if state.lid_closed is False and prev.ac_connected is True and curr.ac_connected is False:
        return state, "AC power disconnected"
    return state, attachment_reason or detachment_reason  # Prefer additions in the same sample.


def bind(library, name, restype, *argtypes):
    fn = getattr(library, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


_kCFStringEncodingUTF8 = 0x08000100


def checked_call(fn, *args) -> None:
    result = fn(*args)
    if result:
        raise RuntimeError(f"{fn.__name__} failed ({result:#x})")


def create_cf_string(cf, text: bytes):
    ptr = ctypes.c_void_p
    ref = bind(cf, "CFStringCreateWithCString", ptr, ptr, ctypes.c_char_p, ctypes.c_uint32)(
        None, text, _kCFStringEncodingUTF8
    )
    if not ref:
        raise RuntimeError(f"could not create string {text!r}")
    return ref


def online_displays(cg, *, builtin: bool) -> list[int] | None:
    uint = ctypes.c_uint32
    online = bind(
        cg, "CGGetOnlineDisplayList", ctypes.c_int, uint, ctypes.POINTER(uint), ctypes.POINTER(uint)
    )
    is_builtin = bind(cg, "CGDisplayIsBuiltin", uint, uint)
    displays, count = (uint * 3)(), uint()
    if not online(len(displays), displays, ctypes.byref(count)):
        return [entry for entry in displays[: count.value] if bool(is_builtin(entry)) == builtin]
    return None


_kPMSetClamshellSleepState = 12
_kIOPSTimeRemainingUnlimited = -2.0


def _is_desktop() -> bool:
    # Apple silicon reports the product name in its firmware device tree. Generic
    # MacNN,N model IDs alone cannot distinguish desktops from notebooks.
    entries = _read_ioreg("-p", "IODeviceTree", "-r", "-n", "product", timeout=2)
    if isinstance(entries, list) and entries and isinstance(entries[0], dict):
        name = entries[0].get("product-name")
        if isinstance(name, bytes) and re.match(
            rb"(?:Mac Studio|Mac mini|Mac Pro|iMac)(?:[ (\x00]|$)", name
        ):
            return True
    # Older machines report a form-factor-specific model identifier.
    try:
        model = subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.model"], timeout=2)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(re.fullmatch(rb"(?:Macmini|MacPro|iMac(?:Pro)?)[0-9]+,[0-9]+", model.strip()))


class LidControl:
    """Read lid, power, and displays directly, and prevent lid sleep. Process exit frees the handles."""

    def __init__(self, iokit, cf, *, dry_run: bool) -> None:
        ptr, uint, status = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        self._iokit, self._cf = iokit, cf
        self.dry_run = dry_run
        self.awake: bool | None = None  # What we last set, or None if unknown.
        get_service = bind(iokit, "IOServiceGetMatchingService", uint, uint, ptr)
        matching = bind(iokit, "IOServiceMatching", ptr, ctypes.c_char_p)(b"IOPMrootDomain")
        service = get_service(0, matching) if matching else 0
        if not service:
            raise RuntimeError("could not find IOPMrootDomain")
        key = create_cf_string(cf, b"AppleClamshellState")
        read = bind(iokit, "IORegistryEntryCreateCFProperty", ptr, uint, ptr, ptr, uint)
        boolean = bind(cf, "CFBooleanGetValue", ctypes.c_ubyte, ptr)
        type_id = bind(cf, "CFGetTypeID", ctypes.c_ulong, ptr)
        bool_id = bind(cf, "CFBooleanGetTypeID", ctypes.c_ulong)
        release = bind(cf, "CFRelease", None, ptr)
        # A missing state alone does not mean there is no lid (e.g. a failed lid sensor).
        value = read(service, key, None, 0)
        self.has_lid = bool(value) or not _is_desktop()
        if value:
            release(value)

        def closed() -> bool | None:
            value = read(service, key, None, 0)
            if not value:
                return None
            try:
                return bool(boolean(value)) if type_id(value) == bool_id() else None
            finally:
                release(value)

        self.closed = closed
        self.power_estimate = bind(iokit, "IOPSGetTimeRemainingEstimate", ctypes.c_double)
        self.cg = ctypes.CDLL(CORE_GRAPHICS)
        if self.has_lid and not dry_run:
            self.connect = uint()
            task = uint.in_dll(ctypes.CDLL(None), "mach_task_self_")
            self.call = bind(
                iokit, "IOConnectCallScalarMethod", status, uint, uint, ptr, uint, ptr, ptr
            )
            open_service = bind(
                iokit, "IOServiceOpen", status, uint, uint, uint, ctypes.POINTER(uint)
            )
            checked_call(open_service, service, task, 0, ctypes.byref(self.connect))

    def on_ac(self) -> bool:
        return self.power_estimate() == _kIOPSTimeRemainingUnlimited

    def external_count(self) -> int | None:
        displays = online_displays(self.cg, builtin=False)
        return len(displays) if displays is not None else None

    def external_attached(self) -> bool | None:
        """Check IORegistry for panels that can be attached but absent from CoreGraphics."""
        iokit, cf = self._iokit, self._cf
        ptr, uint, status = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        with suppress(*API_ERRORS), ExitStack() as cleanup:
            match = bind(iokit, "IOServiceMatching", ptr, ctypes.c_char_p)
            services = bind(
                iokit, "IOServiceGetMatchingServices", status, uint, ptr, ctypes.POINTER(uint)
            )
            next_service = bind(iokit, "IOIteratorNext", uint, uint)
            release_object = bind(iokit, "IOObjectRelease", status, uint)
            read = bind(iokit, "IORegistryEntryCreateCFProperty", ptr, uint, ptr, ptr, uint)
            equal = bind(cf, "CFEqual", ctypes.c_ubyte, ptr, ptr)
            release = bind(cf, "CFRelease", None, ptr)
            key = create_cf_string(cf, _DISPLAY_LOCATION.encode())
            cleanup.callback(release, key)
            external = create_cf_string(cf, _EXTERNAL_LOCATION.encode())
            cleanup.callback(release, external)
            matching = match(_DISPLAY_SERVICE.encode())
            if not matching:
                return None
            iterator = uint()
            checked_call(services, 0, matching, ctypes.byref(iterator))  # Consumes matching.
            cleanup.callback(release_object, iterator.value)
            attached: bool | None = False
            while entry := next_service(iterator.value):
                with ExitStack() as panel:
                    panel.callback(release_object, entry)
                    if not (location := read(entry, key, None, 0)):
                        attached = None
                        continue
                    panel.callback(release, location)
                    if equal(location, external):
                        return True
            return attached
        return None

    def set_awake(self, awake: bool) -> None:
        if not self.has_lid:
            return
        if self.dry_run:
            if awake != self.awake:
                logging.info("Would %s lid sleep", "prevent" if awake else "allow")
        else:
            self.awake = None  # Unknown if the call fails.
            value = (ctypes.c_uint64 * 1)(int(awake))
            checked_call(self.call, self.connect, _kPMSetClamshellSleepState, value, 1, None, None)
        self.awake = awake
