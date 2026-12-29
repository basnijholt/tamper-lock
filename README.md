# Tamper Lock

Tamper Lock keeps an existing macOS desktop session available to automation while making its screen dark, then requests the native lock on returning physical input or hardware changes.
It is **reactive, not a security boundary**: an input or frame can get through, hardware changes can be missed, and a crash or lost permission can leave the desktop exposed.
If you need the session secured, lock it normally.

## Try it

On macOS, install the package into a dedicated, persistent Python 3.11+ environment from a checkout:

```sh
python3 -m venv "$HOME/.local/share/tamper-lock/venv"
"$HOME/.local/share/tamper-lock/venv/bin/python" -m pip install .
PATH="$HOME/.local/share/tamper-lock/venv/bin:$PATH"
tamper-lock run --dry-run
```

Dry-run does not change lock, power, brightness or monitor state.
Stop it with Ctrl-C, then read the [user guide](docs/usage.md) before running the live guard or installing its LaunchAgent.

- `tamper-lock run` starts the live guard in the foreground.
- `tamper-lock install` installs and starts the per-user service.
- `tamper-lock status` reports configuration and launchd state, not monitoring health.
- `tamper-lock uninstall` stops and removes the CLI-managed service, restores normal lid sleep on notebooks, and attempts any pending Dell wake.

`run` and `install` default to 600 idle seconds and 120 seconds of battery grace.
Dell standby is off unless you pass `--dell-standby` on tested hardware.

Tamper Lock is MIT-licensed and extracted from [Bas Nijholt's dotfiles](https://github.com/basnijholt/dotfiles/tree/7d306544beef205103962cdbb5394e99f0eb5f45/configs/nix-darwin).
