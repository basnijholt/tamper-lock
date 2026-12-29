---
icon: lucide/code
---

# Development

From a trusted checkout, use [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/) to run the project checks.

```sh
just test
just lint
just pre-commit
```

The portable `unittest` suite uses mocks for macOS operations and can run on Linux.
CI builds the wheel and source distribution on Linux and macOS at the Python floor and latest version, then tests the installed wheel outside the checkout with a disposable home.
A separate check exercises selected real macOS bindings and an observer LaunchAgent only on a disposable GitHub-hosted Mac.
Use the [hardware checklist](usage.md#hardware-checklist) for behavior CI cannot check.

## Documentation

```sh
just docs
just docs-serve
```

Keep one sentence per Markdown source line.
After changing the CLI, review the executable block in `docs/cli-reference.md` and run `just docs-help` to refresh the committed help output.
This manual recipe uses Python 3.14 and runs only `--help`; never run it on an unreviewed checkout.
Normal builds and CI render the committed reference without executing Markdown.
CI deploys the [documentation](https://tamper-lock.nijho.lt/) only on pushes to `main`.

## Publishing to PyPI

Configure PyPI Trusted Publishing for `basnijholt/tamper-lock` with workflow `release.yml` and environment `pypi`.
Publish a GitHub release with a `v`-prefixed tag matching the version in `pyproject.toml`, such as `v0.1.0`.
The workflow verifies the wheel and source distribution against the tag before publishing to PyPI without an API token.
