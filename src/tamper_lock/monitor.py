"""Listen-only macOS input adapters and the guard's run loop."""

import ctypes
import logging
import plistlib
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager

from . import hardware
from .guard import PhysicalIdle
from .hardware import (
    API_ERRORS,
    CORE_FOUNDATION,
    CORE_GRAPHICS,
    IOKIT,
    MOUSE_KEYBOARD_USAGES,
    LidControl,
    bind,
    kHIDPage_GenericDesktop,
)

__all__ = ["run_physical_idle"]

_kHIDPage_KeyboardOrKeypad = 0x07
_kHIDPage_Button = 0x09
_kHIDPage_Consumer = 0x0C
_kHIDUsage_GD_X = 0x30
_kHIDUsage_GD_Y = 0x31
_kHIDUsage_GD_Wheel = 0x38
_kHIDUsage_Csmr_ACPan = 0x238
_kIOHIDOptionsTypeNone = 0  # Observe only; do not seize devices.
_HID_PRESS_PAGES = (_kHIDPage_KeyboardOrKeypad, _kHIDPage_Button)
_HID_MOTION_USAGES = {
    kHIDPage_GenericDesktop: (_kHIDUsage_GD_X, _kHIDUsage_GD_Y, _kHIDUsage_GD_Wheel),
    _kHIDPage_Consumer: (_kHIDUsage_Csmr_ACPan,),
}


@contextmanager
def _watch_hid_input(hid, cf, current_loop, mode, on_input: Callable[[], None]) -> Generator[None]:
    """Report presses, relative motion, and scrolling from physical keyboards and mice."""
    ptr, uint, index = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_long
    boolean, status = ctypes.c_ubyte, ctypes.c_int
    callback_type = ctypes.CFUNCTYPE(None, ptr, status, ptr, ptr)
    data_create = bind(cf, "CFDataCreate", ptr, ptr, ctypes.c_char_p, index)
    plist_create = bind(cf, "CFPropertyListCreateWithData", ptr, ptr, ptr, ctypes.c_ulong, ptr, ptr)
    release = bind(cf, "CFRelease", None, ptr)
    create = bind(hid, "IOHIDManagerCreate", ptr, ptr, uint)
    match = bind(hid, "IOHIDManagerSetDeviceMatchingMultiple", None, ptr, ptr)
    register = bind(hid, "IOHIDManagerRegisterInputValueCallback", None, ptr, callback_type, ptr)
    schedule = bind(hid, "IOHIDManagerScheduleWithRunLoop", None, ptr, ptr, ptr)
    unschedule = bind(hid, "IOHIDManagerUnscheduleFromRunLoop", None, ptr, ptr, ptr)
    open_manager = bind(hid, "IOHIDManagerOpen", status, ptr, uint)
    close = bind(hid, "IOHIDManagerClose", status, ptr, uint)
    element_of = bind(hid, "IOHIDValueGetElement", ptr, ptr)
    page_of = bind(hid, "IOHIDElementGetUsagePage", uint, ptr)
    usage_of = bind(hid, "IOHIDElementGetUsage", uint, ptr)
    relative = bind(hid, "IOHIDElementIsRelative", boolean, ptr)
    integer = bind(hid, "IOHIDValueGetIntegerValue", index, ptr)

    @callback_type
    def on_value(_context, result, _sender, value):
        if result or not value:
            return
        element = element_of(value)
        page = page_of(element)
        # Recognize presses without reading individual key or button IDs.
        relevant = page in _HID_PRESS_PAGES or (
            page in _HID_MOTION_USAGES
            and relative(element)
            and usage_of(element) in _HID_MOTION_USAGES[page]
        )
        if relevant and integer(value):
            on_input()

    # Match physical mouse/keyboard collections only, not device-arrival events.
    matching = plistlib.dumps(
        [
            {
                "DeviceUsagePage": kHIDPage_GenericDesktop,
                "DeviceUsage": usage,
                "Transport": transport,
            }
            for usage in MOUSE_KEYBOARD_USAGES
            for transport in (
                "USB",
                "Bluetooth",
                "BluetoothLowEnergy",
                "Bluetooth Low Energy",
                "FIFO",
                "SPI",
            )
        ]
    )
    with ExitStack() as cleanup:
        data = data_create(None, matching, len(matching))
        if not data:
            raise RuntimeError("could not create HID matching data")
        cleanup.callback(release, data)
        matches = plist_create(None, data, 0, None, None)
        if not matches:
            raise RuntimeError("could not parse HID matches")
        cleanup.callback(release, matches)
        manager = create(None, _kIOHIDOptionsTypeNone)
        if not manager:
            raise RuntimeError("could not create HID manager")
        cleanup.callback(release, manager)
        match(manager, matches)
        register(manager, on_value, None)
        schedule(manager, current_loop, mode)
        cleanup.callback(unschedule, manager, current_loop, mode)
        open_result = open_manager(manager, _kIOHIDOptionsTypeNone)
        if open_result:
            raise RuntimeError(
                f"could not open physical HID devices ({uint(open_result).value:#010x})"
            )
        cleanup.callback(close, manager, _kIOHIDOptionsTypeNone)
        yield  # The suspended generator owns on_value until the manager is torn down.


_kCGEventTapDisabledByTimeout = 0xFFFFFFFE
_kCGEventTapDisabledByUserInput = 0xFFFFFFFF
_kCGEventSourceUnixProcessID = 41
_kCGEventSourceUserData = 42
_kCGEventSourceStateID = 45
_kCGEventSourceStateHIDSystemState = 1
_kCGMouseEventDeltaX = 4
_kCGMouseEventDeltaY = 5
_kCGEventLeftMouseDown = 1
_kCGEventRightMouseDown = 3
_kCGEventMouseMoved = 5
_kCGEventLeftMouseDragged = 6
_kCGEventScrollWheel = 22
_NSEventTypeGesture = 29  # No public CGEventType name for gestures.
_kCGHIDEventTap = 0  # Works without root.
_kCGHeadInsertEventTap = 0
_kCGEventTapOptionListenOnly = 1
# The tap listens only for pointer events, never key events.
_POINTER_EVENTS = (
    _kCGEventLeftMouseDown,
    _kCGEventRightMouseDown,
    _kCGEventMouseMoved,
    _kCGEventLeftMouseDragged,
    _kCGEventScrollWheel,
    _NSEventTypeGesture,
)


@contextmanager
def _watch_pointer_events(cf, current_loop, mode, on_input: Callable[[], None]) -> Generator[None]:
    """Report physical pointer events because the built-in trackpad sends no input to the HID manager."""
    ptr, uint, index = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_long
    cg = ctypes.CDLL(CORE_GRAPHICS)
    callback_type = ctypes.CFUNCTYPE(ptr, ptr, uint, ptr, ptr)
    create_tap = bind(
        cg, "CGEventTapCreate", ptr, uint, uint, uint, ctypes.c_uint64, callback_type, ptr
    )
    event_field = bind(cg, "CGEventGetIntegerValueField", ctypes.c_int64, ptr, uint)
    enable = bind(cg, "CGEventTapEnable", None, ptr, ctypes.c_bool)
    invalidate = bind(cf, "CFMachPortInvalidate", None, ptr)
    release = bind(cf, "CFRelease", None, ptr)

    @callback_type
    def on_pointer(_proxy, kind, event, _context):
        if kind in (_kCGEventTapDisabledByTimeout, _kCGEventTapDisabledByUserInput):
            enable(tap, True)
            return event
        # Synthetic events carry the poster's PID, its user data, or a non-hardware state.
        physical = (
            event_field(event, _kCGEventSourceUnixProcessID)
            == event_field(event, _kCGEventSourceUserData)
            == 0
            and event_field(event, _kCGEventSourceStateID) == _kCGEventSourceStateHIDSystemState
        )
        # Skip moves without a delta.
        if physical and (
            kind != _kCGEventMouseMoved
            or event_field(event, _kCGMouseEventDeltaX)
            or event_field(event, _kCGMouseEventDeltaY)
        ):
            on_input()
        return event

    mask = sum(1 << kind for kind in _POINTER_EVENTS)
    with ExitStack() as cleanup:
        tap = create_tap(
            _kCGHIDEventTap,
            _kCGHeadInsertEventTap,
            _kCGEventTapOptionListenOnly,
            mask,
            on_pointer,
            None,
        )
        if not tap:
            raise RuntimeError("could not create pointer event tap")
        cleanup.callback(release, tap)
        cleanup.callback(invalidate, tap)
        create_source = bind(cf, "CFMachPortCreateRunLoopSource", ptr, ptr, ptr, index)
        source = create_source(None, tap, 0)
        if not source:
            raise RuntimeError("could not create run loop source")
        cleanup.callback(release, source)
        bind(cf, "CFRunLoopAddSource", None, ptr, ptr, ptr)(current_loop, source, mode)
        yield  # The run loop may call on_pointer until the tap is invalidated.


_kIOHIDRequestTypeListenEvent = 1
_kIOHIDAccessTypeGranted = 0
_kCFRunLoopRunTimedOut = 3
_MANAGED_WAKE_TIMEOUT = 4  # Allow for the helper's 2s display lookup and first wake attempt.


def run_physical_idle(
    idle: PhysicalIdle,
    *,
    managed: bool,
    uninstall_requested: Callable[[], bool] | None = None,
) -> int:
    ptr, uint = ctypes.c_void_p, ctypes.c_uint32
    stopping = False
    on_console = hardware.is_console_user if managed and idle.dry_run else idle.on_console

    def on_input() -> None:
        if not stopping and on_console():
            idle.input()

    def stop(_signum, _frame):
        # Raising inside a ctypes input callback could lose the shutdown request.
        nonlocal stopping
        stopping = True

    def stop_guard() -> None:
        permanent = not managed or (uninstall_requested is not None and uninstall_requested())
        idle.stop(
            permanent=permanent,
            recover_wake=not managed,
            wake_timeout=_MANAGED_WAKE_TIMEOUT if not permanent else None,
        )

    try:
        with ExitStack() as cleanup:
            if not on_console():
                logging.warning("Console user changed; no guard started")
                return 1
            signals: tuple[signal.Signals, ...] = (signal.SIGINT, signal.SIGTERM)
            if not managed:
                signals += (signal.SIGHUP,)
            for signum in signals:
                previous_handler = signal.signal(signum, stop)
                cleanup.callback(signal.signal, signum, previous_handler)
            cleanup.callback(stop_guard)
            hid = ctypes.CDLL(IOKIT)
            cf = ctypes.CDLL(CORE_FOUNDATION)
            try:
                idle.lid = LidControl(hid, cf, dry_run=idle.dry_run)
            except API_ERRORS as exc:
                logging.warning("Lid sleep control unavailable: %s", exc)
            run = None
            allow_hold = False
            try:
                check_access = bind(hid, "IOHIDCheckAccess", uint, uint)
                if check_access(_kIOHIDRequestTypeListenEvent) != _kIOHIDAccessTypeGranted:
                    raise RuntimeError(f"Input Monitoring not allowed for {sys.executable}")
                current_loop = bind(cf, "CFRunLoopGetCurrent", ptr)()
                mode = ptr.in_dll(cf, "kCFRunLoopDefaultMode")
                cleanup.enter_context(_watch_hid_input(hid, cf, current_loop, mode, on_input))
                run = bind(
                    cf, "CFRunLoopRunInMode", ctypes.c_int, ptr, ctypes.c_double, ctypes.c_ubyte
                )
                cleanup.enter_context(_watch_pointer_events(cf, current_loop, mode, on_input))
                allow_hold = True
            except API_ERRORS as exc:
                logging.warning(
                    "Physical input monitoring incomplete (%s); no open or docked auto-lock hold",
                    exc,
                )

            cleanup.callback(
                idle.invalidate_hardware
            )  # No join: pending reads cannot act on their own.
            while not stopping:
                if not on_console():
                    logging.info("Console user changed; relinquishing the live guard")
                    break
                idle.poll_hardware(allow_hold=allow_hold)
                if stopping:
                    break
                if run is None:
                    time.sleep(1)  # An empty CF run loop returns immediately.
                elif run(mode, 1.0, False) != _kCFRunLoopRunTimedOut:
                    if allow_hold and not stopping:
                        raise RuntimeError("HID run loop stopped")
                    run = None
    except (*API_ERRORS, subprocess.SubprocessError) as exc:
        logging.warning("Physical idle monitoring unavailable: %s", exc)
        return 1
    if stopping and managed:
        raise SystemExit(1)
    return 0
