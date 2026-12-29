default:
    @just --list

# Run the portable tests, never the hosted macOS checks.
test:
    env -u VIRTUAL_ENV -u PYTHONPATH -u RUNNER_ENVIRONMENT uv run --locked --no-default-groups python -B -m unittest discover -s tests -v

# Run the same static checks as CI.
lint:
    env -u VIRTUAL_ENV uv run --locked --python 3.14 prek run --all-files

# Register the repository's hooks with Git.
pre-commit:
    env -u VIRTUAL_ENV uv run --locked --python 3.14 prek install

# Build the documentation.
docs:
    env -u VIRTUAL_ENV uv run --locked --python 3.14 --no-default-groups --group docs zensical build --clean

# Preview the documentation locally.
docs-serve:
    env -u VIRTUAL_ENV uv run --locked --python 3.14 --no-default-groups --group docs zensical serve

# Regenerate help only after reviewing the code in the tracked reference page.
docs-help:
    @git ls-files --error-unmatch -- docs/cli-reference.md >/dev/null
    @test ! -L docs && test ! -L docs/cli-reference.md && test -f docs/cli-reference.md
    env -u VIRTUAL_ENV -u PYTHONPATH uv run --locked --python 3.14 --no-default-groups --group docs markdown-code-runner docs/cli-reference.md
