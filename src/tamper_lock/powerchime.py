"""Opt in to the charging wake workaround without replacing existing settings."""

import plistlib
import subprocess
import sys
from xml.parsers.expat import ExpatError

__all__ = ["suppress_charging_wake"]

_DOMAIN = "com.apple.PowerChime"
_KEY = "ChimeOnNoHardware"
_ALTERNATIVE = "ChimeOnAllHardware"
_ERRORS = (OSError, subprocess.SubprocessError, ValueError, ExpatError)


def _defaults(*args: str) -> bytes:
    return subprocess.run(
        ["/usr/bin/defaults", *args], check=True, capture_output=True, timeout=5
    ).stdout


def _export(*scope: str) -> dict[str, object]:
    data = _defaults(*scope, "export", _DOMAIN, "-")
    try:
        prefs = plistlib.loads(data)
    except (AttributeError, IndexError) as exc:  # Malformed XML plist values or nesting.
        raise plistlib.InvalidFileException() from exc
    if not isinstance(prefs, dict):
        raise plistlib.InvalidFileException()
    return prefs


def _refuse(message: str) -> int:
    print(f"tamper-lock: PowerChime: {message}", file=sys.stderr)
    return 1


def suppress_charging_wake() -> int:
    """Set and verify the account preference only if both scopes allow it."""
    try:
        user = _export()
        host = _export("-currentHost")
    except _ERRORS:
        return _refuse(
            f"could not read both preference scopes; no write; inspect {_DOMAIN} exports"
        )

    if (
        host.keys() & {_KEY, _ALTERNATIVE}
        or _ALTERNATIVE in user
        or (_KEY in user and user[_KEY] is not True)
    ):
        return _refuse("existing charging-chime setting left unchanged; inspect both scopes")
    if _KEY in user:
        return 0

    try:
        _defaults("write", _DOMAIN, _KEY, "-bool", "true")
        if _export().get(_KEY) is not True:
            raise ValueError("expected Boolean true after write")
    except _ERRORS:
        return _refuse(f"could not set or verify {_KEY}; check the user preference manually")
    print(f"PowerChime: verified {_KEY} as Boolean true; wait for its next launch")
    return 0
