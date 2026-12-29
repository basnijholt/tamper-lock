---
icon: lucide/terminal
---

# Getting started

> [!WARNING]
> Tamper Lock is **reactive, not a security boundary**.
> An input or frame can get through, hardware changes can be missed, and a crash or lost permission can leave the desktop exposed.
> If you need the session secured, lock it normally.

## Install a persistent executable

Use the account logged in at the Mac's local console, without `sudo`.
Tamper Lock requires Python 3.11 or newer and has no Python runtime dependencies.
If you installed with `uv tool install`, keep that environment in place while the LaunchAgent uses it.
For a dedicated venv instead, clone the [GitHub repository](https://github.com/basnijholt/tamper-lock) and run the following from the checkout root:

```sh
python3 -m venv "$HOME/.local/share/tamper-lock/venv"
"$HOME/.local/share/tamper-lock/venv/bin/python" -m pip install .
"$HOME/.local/share/tamper-lock/venv/bin/tamper-lock" --help
```

Use that absolute `tamper-lock` path in the examples, or add the venv's `bin` directory to your shell's startup `PATH`.
Read [Usage & recovery](usage.md#restart-upgrade-and-removal) before replacing or deleting an environment used by the LaunchAgent.

## Observe first

```sh
tamper-lock run --dry-run
```

Dry-run does not lock the Mac or change power, brightness, lid sleep or monitor state.
Stop it with Ctrl-C.
Read [Before running it live](usage.md#before-running-it-live) for how to interpret dry-run messages and Input Monitoring warnings.
Use the [hardware checklist](usage.md#hardware-checklist) to check your own Mac before depending on any of its behavior.
