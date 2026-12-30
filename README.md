<p align="center">
  <img src="https://raw.githubusercontent.com/basnijholt/tamper-lock/main/docs/assets/logo.svg" width="104" height="104" alt="Tamper Lock logo">
</p>

<h1 align="center">Tamper Lock</h1>

<p align="center">Keep a Mac available to automation with the screen dark.</p>

<p align="center">
  <a href="https://github.com/basnijholt/tamper-lock/actions/workflows/ci.yml"><img src="https://github.com/basnijholt/tamper-lock/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://tamper-lock.nijho.lt/getting-started/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&amp;logoColor=white" alt="Python 3.11+"></a>
  <a href="https://tamper-lock.nijho.lt/usage/"><img src="https://img.shields.io/badge/platform-macOS-202c3d?logo=apple&amp;logoColor=white" alt="macOS"></a>
  <a href="https://github.com/basnijholt/tamper-lock/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-0f766e" alt="MIT license"></a>
</p>

<p align="center">
  <a href="https://tamper-lock.nijho.lt/">Docs</a> ·
  <a href="https://tamper-lock.nijho.lt/usage/">Usage &amp; recovery</a> ·
  <a href="https://tamper-lock.nijho.lt/cli-reference/">CLI reference</a> ·
  <a href="https://tamper-lock.nijho.lt/development/">Development</a>
</p>

An agent clicking through an app or an overnight desktop UI test needs an existing, unlocked macOS session.
Unlike a headless job, it can't keep using the desktop if the Mac locks or sleeps.
Leaving the session unlocked instead means the next person at the keyboard can use it too.

> [!WARNING]
> Tamper Lock is **reactive, not a security boundary**.
> An input or frame can get through, hardware changes can be missed, and a crash or lost permission can leave the desktop exposed.
> If you need the session secured, lock it normally.

With Tamper Lock running, start a desktop UI test on a supported MacBook that's plugged into power but not docked, then walk away.
The test can keep working in the same session with the built-in display dark.
By default, if you move the pointer with the trackpad after ten minutes without physical input, Tamper Lock requests the native macOS lock.
Tamper Lock doesn't lock the Mac just because the timer expires.
If the MacBook is undocked and on AC, the guard can also keep it awake with its lid closed and request a lock when you open it.
If you unplug the Mac while it is held closed and undocked, a short battery grace period gives you time to reconnect power before the guard requests a lock and allows lid sleep.

The guard relies on Input Monitoring and uses heuristics to tell physical input from synthetic events, so it can get the distinction wrong.
It never signs in or unlocks the Mac.

## Try it

On macOS, install from GitHub with [uv](https://docs.astral.sh/uv/) as the logged-in user, without `sudo`.
This installs a persistent tool, not a temporary `uvx` environment.

```sh
uv tool install --python 3.14 'git+https://github.com/basnijholt/tamper-lock.git'
uv tool update-shell
```

Open a new terminal so the updated `PATH` takes effect, then start in observation mode:

```sh
tamper-lock run --dry-run
```

Dry-run observes without changing lock, power, brightness or monitor state.
Stop it with Ctrl-C, then read [Usage & recovery](https://tamper-lock.nijho.lt/usage/) before running live or installing the LaunchAgent.
See [Getting started](https://tamper-lock.nijho.lt/getting-started/) to use a dedicated Python 3.11+ venv instead.

## Commands

| Command | Purpose |
| --- | --- |
| `tamper-lock run` | Observe with `--dry-run` or start the live guard in the foreground. |
| `tamper-lock install` | Install and start the per-user LaunchAgent. |
| `tamper-lock status` | Report configuration and launchd state, not monitoring health. |
| `tamper-lock uninstall` | Stop and remove the CLI-managed service and attempt to restore lid sleep and complete any pending Dell wake. |
| `tamper-lock suppress-charging-wake` | Opt in to an [account-wide workaround](https://tamper-lock.nijho.lt/usage/#optional-charging-wake-workaround) that may also mute the charging sound. |

`run` and `install` default to **600 seconds** of physical idle and **120 seconds** of battery grace.
Dell standby is opt-in with `--dell-standby` and limited to supported MacBooks whose battery reading confirms they are plugged into AC.
The only connected external display must be a compatible Dell on Thunderbolt input `0x19`.
On desktop Macs, the guard still monitors hardware and physical input but does not start new Dell standby.

Brightness restoration is best effort, and the saved level is kept only in the running guard process.
If the built-in panel is unavailable during a restart or stop, it can stay at zero brightness after you reopen the lid.
Open the lid before a planned restart or stop if applicable, and use the brightness-up key if needed.

## License

[MIT](https://github.com/basnijholt/tamper-lock/blob/main/LICENSE), extracted from [Bas Nijholt's dotfiles](https://github.com/basnijholt/dotfiles/tree/7d306544beef205103962cdbb5394e99f0eb5f45/configs/nix-darwin).
