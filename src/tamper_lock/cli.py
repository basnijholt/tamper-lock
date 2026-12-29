"""Four commands for the guard and its per-user service."""

import argparse
import logging
import os
import subprocess
import sys
from collections.abc import Sequence

from . import guard, hardware, monitor, service


def _seconds(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="React to physical activity in a macOS session.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="observe or guard the session in the foreground")
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="observe without changing power, display, or lock state",
    )
    install = commands.add_parser("install", help="install and start a per-user Aqua LaunchAgent")
    commands.add_parser("status", help="show configuration and launchd state")
    commands.add_parser("uninstall", help="stop and remove only the CLI-managed LaunchAgent")
    defaults = guard.Settings()
    for command in (run, install):
        command.add_argument(
            "--idle-seconds",
            type=_seconds,
            default=defaults.idle_seconds,
            help="positive physical idle threshold in seconds (default: %(default)s)",
        )
        command.add_argument(
            "--battery-grace-seconds",
            type=_seconds,
            default=defaults.battery_grace_seconds,
            help="closed, undocked battery grace in seconds (default: %(default)s)",
        )
        command.add_argument(
            "--dell-standby", action="store_true", help="opt in to Dell DDC standby on input 0x19"
        )
    args = parser.parse_args(argv)
    if getattr(args, "idle_seconds", None) == 0:
        parser.error("--idle-seconds must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if sys.platform != "darwin" or os.geteuid() == 0:
            raise service.ServiceError("Run as the logged-in macOS user, without sudo")
        manager = service.Service()
        if args.command == "status":
            print(manager.status())
        elif args.command == "uninstall":
            print("Uninstalled." if manager.uninstall() else "Not configured by this CLI.")
        else:
            settings = guard.Settings(
                args.idle_seconds, args.battery_grace_seconds, args.dell_standby
            )
            if args.command == "install":
                service.check_persistent_python()
                flags = [
                    "--idle-seconds",
                    str(settings.idle_seconds),
                    "--battery-grace-seconds",
                    str(settings.battery_grace_seconds),
                ]
                if settings.dell_standby:
                    flags.append("--dell-standby")
                manager.install(flags)
                print(
                    f"Installed {manager.plist}; see {manager.log} for startup and monitoring warnings."
                )
            elif args.dry_run and not service.is_cli_agent():
                return monitor.run_physical_idle(
                    guard.PhysicalIdle(dry_run=True, settings=settings), managed=False
                )
            else:
                if service.is_cli_agent() and not hardware.is_console_user():
                    return 0  # KeepAlive retries when this account is back on the console.
                service.require_console()
                managed = manager.managed_run()
                with service.live_guard(wait=managed, read_only=args.dry_run):
                    managed = manager.managed_run()
                    return monitor.run_physical_idle(
                        guard.PhysicalIdle(dry_run=args.dry_run, settings=settings),
                        managed=managed,
                        uninstall_requested=manager.uninstall_requested if managed else None,
                    )
    except (OSError, service.ServiceError, subprocess.SubprocessError) as exc:
        print(f"tamper-lock: {exc}", file=sys.stderr)
        return 1
    return 0
