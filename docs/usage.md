---
icon: lucide/book-open
---

# Usage & recovery

> [!WARNING]
> Tamper Lock is **reactive, not a security boundary**.
> A dark display does not mean the session is locked.
> If you need the session secured, lock it normally.

## Before running it live

Use the account currently on the Mac’s local console and a persistent Python 3.11+ environment, such as the dedicated venv in the [installation guide](getting-started.md#install-a-persistent-executable).
Do not use `sudo`, a temporary `uvx` or pipx run environment, or a disposable build checkout as the service's interpreter.
The installer checks that the exact interpreter can import the package in isolation, but cannot guarantee you will not later move or delete it.

Start with `tamper-lock run --dry-run` in the logged-in session and stop it with Ctrl-C.
It reads hardware and may listen for physical input; it does not lock, create power assertions, change brightness or lid sleep, or send monitor commands.
It also leaves any pending monitor wake intact.
Dry-run messages are hypothetical and do not confirm that the live macOS APIs will succeed.

Tamper Lock checks for Input Monitoring but never requests or grants it.
If you choose to enable it, add the Python executable named in the warning in **System Settings → Privacy & Security → Input Monitoring**, then restart the guard.
A foreground run may be attributed to the terminal, so check again in the service log after installing.
No service mode signs in, unlocks, changes native idle-lock preferences, or bypasses FileVault.

## Foreground or service, not both

```sh
tamper-lock run --idle-seconds 600 --battery-grace-seconds 120
```

Stop a live foreground run with Ctrl-C or SIGTERM, or by closing its terminal (SIGHUP).
It attempts to restore brightness and complete any owed Dell wake before exiting.
On a Mac with a lid it also allows normal lid sleep, locking first if the lid is closed or unreadable.
To run at GUI login instead, stop the foreground process and use:

```sh
tamper-lock install --idle-seconds 600 --battery-grace-seconds 120
tamper-lock status
```

The installer creates `~/Library/LaunchAgents/tamper-lock.plist` with launchd label `org.nixos.tamper-lock` and logs to `~/Library/Logs/tamper-lock.log`.
It refuses to replace an existing job or file; if nix-darwin owns the service, use nix-darwin instead.
If installation fails while loading the job, the installer removes its plist and tries to unload any job it registered.
If it cannot confirm removal, save your work, fully log out of the account that ran the installer (do not just switch users), then log back in and retry `tamper-lock install`.
`status` reports configuration, whether a job is loaded, and its PID if running.
A PID is not proof that Input Monitoring or any other macOS operation works.
Only one live guard can change the Mac’s hardware at a time, even when multiple users are logged in.
With Fast User Switching, the departing guard restores normal lid sleep and releases its power assertions before another guard can start.
A foreground run must be started again manually, whereas a managed service retries through launchd and can resume when its account is back on the console.
A Dell wake owed by a departing account is left pending for that account; use the monitor’s controls if the panel stays dark after a switch.
Leave the empty coordination file `/Users/Shared/.org.nixos.tamper-lock.lock` in place, even after uninstall.

The shared options take whole seconds: `--idle-seconds` must be positive (default `600`) and `--battery-grace-seconds` nonnegative (default `120`; `0` disables the grace period).
Dell standby is opt-in with `--dell-standby` and limited to supported MacBooks whose battery reading confirms they are plugged into AC.
The only connected external display must be a compatible Dell on Thunderbolt input `0x19`.
Without the option, the guard never probes or starts new standby, but may still request a lock and send a wake to attached displays if an earlier run left an outstanding wake.

## What to expect

- On AC, the guard prevents lid sleep; a closed, undocked Mac can stay awake with its built-in panel dark.
- If AC drops while already held closed and undocked, reconnecting power cancels the grace period; opening the lid requests a lock immediately, and expiry requests lock before allowing sleep.
- With working input monitoring, the guard may delay auto-lock at half the idle threshold and darken supported panels at the full threshold; a detected playback wake lock defers idle dimming.
- After the full threshold, physical input or a detected hardware change requests a lock; Bluetooth input counts, but Bluetooth device disconnects do not count by themselves.
- If HID monitoring or the pointer tap is unavailable, the guard warns and does not hold off native auto-lock when open or docked; lid/power and hardware checks can still act, and any working input watcher can still request locks.
- If the lock API is unavailable, display sleep is attempted instead; a dark display is **not** proof of a locked session.

The underlying macOS APIs and hardware support vary, and passing a hardware check once does not make this a security boundary.
On an identified desktop Mac, physical-input and hardware monitoring still run, but the guard does not start new Dell standby, set lid sleep, or lock just to restore lid sleep.
Missing lid information on a notebook or unrecognized model is treated as unknown, not as proof there is no lid.
macOS can restore lid sleep independently, for example on an external display disconnect.

On a closed, undocked MacBook on AC, the guard also requests a separate `PreventSystemSleep` assertion so the system can stay awake if macOS wakes on reconnect after a long outage.
It stays registered through lock and grace expiry but is inactive on battery, so the Mac can still sleep after expiry.
It does not wake a sleeping Mac, prevent macOS from dropping to a dark wake, or guarantee that a short unplug and reconnect leaves the session unlocked.
The guard releases it on lid open, external display attachment (including a dark panel still visible in IORegistry), console handoff, or stop.

## Optional charging wake workaround

During a short outage, reconnecting before battery grace expires cancels the guard's timeout, but macOS can still lock the session independently after a PowerChime charging display wake.
The optional workaround targets that wake, not the guard's separate AC sleep assertion for recovery after a long outage.
It does not prevent the guard from requesting a lock when grace expires or unlock a session that is already locked.

This undocumented preference can also suppress the charging sound for the entire macOS account, not just while the lid is closed or the guard is running.
macOS may ignore the preference or change its behavior in a future update.
The command is an explicit opt-in; neither the other CLI commands nor guard startup apply it.

Before opting in (or enabling external activation), record both preference scopes as the affected macOS user, without `sudo`:

```sh
/usr/bin/defaults export com.apple.PowerChime -
/usr/bin/defaults -currentHost export com.apple.PowerChime -
```

An unreadable export is not evidence that the keys are absent.
To opt in as that user, run:

```sh
tamper-lock suppress-charging-wake
```

The command writes only the user key `ChimeOnNoHardware` as Boolean true, and only if neither `ChimeOnNoHardware` nor `ChimeOnAllHardware` is present in either scope.
An existing user Boolean true with no conflicting setting is a no-op.
Other existing values, conflicting keys, or unreadable exports cause it to refuse without writing.
The scope checks and write are not atomic, so avoid editing those preferences concurrently.

The command reads back any write, and you can rerun both exports to verify that `ChimeOnNoHardware` is `<true/>` in the user scope and absent in the current-host scope, and that `ChimeOnAllHardware` is absent in both.
A failed write or verification is reported without retrying or deleting the key; inspect the preferences manually.
Wait for PowerChime's next normal launch, such as after a fresh login, before testing the effect.
The command does not quit or restart PowerChime.

Uninstalling Tamper Lock does not undo this account preference.
For manual rollback, disable any external activation that applies it first, then rerun both exports.
Only if you know both keys were absent in both scopes before opting in, the key is still owned by this change, and the user value is still Boolean true, delete it as that same user:

```sh
/usr/bin/defaults delete com.apple.PowerChime ChimeOnNoHardware
```

If the original state or ownership is uncertain, leave the preference alone.
PowerChime picks up the rollback on its next normal launch if it honors the preference.

## Restart, upgrade, and removal

Open the lid before a planned restart or stop, if applicable.

A service restart on AC deliberately does not clear the closed-lid override, but the outgoing guard still releases its power assertions.
To restart an installed service after changing Input Monitoring, use `launchctl kill SIGTERM "gui/$(id -u)/org.nixos.tamper-lock"` from the logged-in account.
SIGTERM lets the outgoing guard attempt brightness restoration and stop its monitor helper before launchd restarts it via `KeepAlive`.
Except during CLI uninstall, when the managed guard stops on a signal or exits after an error, it makes a brief, best-effort attempt to complete any pending Dell wake if its account is still on the console, requesting a lock first if one is still owed.
Allow for launchd’s five-second restart throttle.
If a replacement starts, its first poll checks for any remaining Dell wake.
For permanent removal, open the lid if applicable, log in to Aqua, and run `tamper-lock uninstall` **before** deleting or replacing the Python environment.
Uninstall unloads only its own job and leaves the log intact.
A running agent treats uninstall as a permanent stop, requesting a lock before attempting to restore brightness if the lid is closed or its state is unknown.
After launchd finishes unloading the job, uninstall removes its plist and attempts to restore normal lid sleep and complete any pending Dell wake itself.
If uninstall is interrupted or times out before removing the plist, leave the lid open, return to the original console account and rerun `tamper-lock uninstall` before deleting the Python environment.
Until the plist is removed, the service may start again at GUI login.
If recovery fails after plist removal, the command reports failure and the service stays removed.
Rerunning uninstall after plist removal does not retry recovery.
To change service options or upgrade safely, uninstall, update the package in the persistent environment, and install again with your chosen flags.

If the guard was killed, manually unloaded, or uninstalled by deleting files, it might not have restored brightness or normal lid sleep.
Brightness restoration is best effort, and the saved level is kept only in the running guard process.
If the built-in panel is unavailable during a restart or stop, it can stay at zero brightness after you reopen the lid.
Use the brightness-up key if the built-in panel stays dark.
If the Dell wake does not complete, use the monitor's own controls.
A failed or timed-out Dell wake leaves its obligation in `~/.tamper-lock-ddc.lock`, so a later live run on the same account can retry when the display is connected.
If CoreGraphics reports no external display, the live guard checks IORegistry about every 20 seconds while a wake is pending, so a reconnected panel can recover even if it is still dark.
Do not edit or delete a valid marker; its contents are zero, one or two NUL bytes.
Uninstall refuses to use an invalid marker and leaves it untouched.
If that path contains an unrelated file, preserve it elsewhere after checking it and with the guard stopped, and use the display's controls to wake it manually.
If normal lid sleep does not return after a clean stop or uninstall, keep the lid open, secure the session, and restart the Mac locally before relying on lid sleep.
For permanent removal of a declarative installation, use the external manager rather than this CLI's uninstall.
The best-effort Dell wake does not reset the AC lid-sleep override, so follow the external manager's power-reset procedure separately.

A declarative owner can invoke the same guard directly with its pinned interpreter (add `--dell-standby` only on compatible hosts):

```sh
/absolute/path/to/python -I -S /absolute/path/to/tamper-lock/src run
```

To opt in declaratively, invoke `suppress-charging-wake` in place of `run` in a separate call as the affected account, not as part of guard startup.

## Hardware checklist

Use a test account, save your work, and keep a local way to see and unlock the display.

1. With the lid open, verify Input Monitoring warnings with `run --dry-run`.
   Confirm the expected mouse, trackpad and keyboard activity affects the idle observation.
2. In a live run, wait beyond the idle threshold, then touch the trackpad or a key and confirm the native lock.
   Verify video playback is not interrupted by idle dimming.
3. Undocked on AC, close the lid and check that the computer stays awake and dark; open it and verify the session requests a lock.
4. With the lid closed and undocked, use `pmset -g assertions` to look for `Closed lid AC recovery` separately from `Physical idle lock`.
   For a short outage, reconnect before grace expires and record whether the Mac is reachable and whether macOS locked it.
   In a separate trial, open the lid during grace and confirm the lock is requested before the panel returns and the AC assertion is gone.
   For a long outage, wait for lock and sleep before reconnecting, then check whether the Mac becomes and stays reachable (for example, over SSH if already enabled) without unlocking the session.
5. If using Dell support, verify its input and confirm standby and lock-before-wake.
   Test the monitor's own controls as a fallback.
6. Check with `pmset -g assertions` that the AC assertion disappears when you open the lid, attach an external display, switch console users, or stop the guard.
   If testing a Dell that remains dark when reconnected, check that it excludes the AC assertion even before CoreGraphics lists the display.
   After a permanent stop or uninstall, check whether brightness and normal lid sleep return.

Hosted CI checks the installed commands, launchd behavior and selected macOS API bindings; it cannot validate this physical-device checklist or privacy approval on your hardware.
