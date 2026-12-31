# Templatebot

Templatebot creates new projects and files based on templates in Rubin Observatory's https://github.com/lsst/templates repository.
Templatebot works with the [Squarebot](https://github.com/lsst-sqre/squarebot) Slack front-end.

## Development

Development requires [uv](https://docs.astral.sh/uv/) (0.11.x) for managing the
virtual environment and dependencies, and Python 3.14 (see `.python-version`).
The test suite stands up Kafka with [testcontainers](https://testcontainers.com),
so Docker (or Colima on macOS) must be running.

To bootstrap a development environment, sync the dependencies from the committed
`uv.lock` and install the Git hooks with prek:

```bash
make init
```

This runs `uv sync --frozen --all-groups` followed by `prek install`. uv
manages the `.venv` for you, so no manual `uv venv` / `source` is needed.

Common tasks are exposed as `make` targets that delegate to nox and prek:

```bash
make lint     # Lint the code with prek
make typing   # Run mypy
make test     # Run the test suite (requires Docker for Kafka)
make run      # Run the application in development mode
```

The underlying nox sessions can also be run directly. nox lives in its own
dependency group, so invoke it through uv:

```bash
uv run --only-group=nox nox                  # Run lint, typing, and test
uv run --only-group=nox nox -s lint          # Run the hooks with prek
uv run --only-group=nox nox -s typing        # Run mypy
uv run --only-group=nox nox -s test          # Run tests (requires Docker)
uv run --only-group=nox nox -s test-coverage # Run tests with a coverage report
uv run --only-group=nox nox -s run           # Run the dev server with auto-reload
```

### Updating dependencies and hooks

To update the uv lockfile and the hooks, and re-install the dependencies:

```bash
make update
```

This runs `make update-deps` followed by `make init`. `make update-deps` moves
every package in `uv.lock` to its newest release, updates the hooks, and sets
`UV_VERSION` in the workflows and the uv image in the `Dockerfile` to the
newest uv release, which is the one it has just locked in `uv.lock`.

prek runs the hooks in `.pre-commit-config.yaml`. Each hook repository is
pinned to a commit, and a comment names the tag of that commit:

```yaml
rev: 3e8a8703264a2f4a69428a0aa4dcb512790b2c8c  # frozen: v6.0.0
```

`make update-deps` runs `prek autoupdate --freeze --cooldown-days 7`, which
moves each hook to its newest tag that is at least seven days old and updates
the commit and the comment together. It also passes the tag patterns in the
`PREK_EXCLUDE_TAGS` variable of the `Makefile` as `--exclude-tag` options, so
that a hook doesn't move to a pre-release tag such as `v4.0.0-alpha.8` or
`10.0.0b4`. Don't run a plain `prek autoupdate`: it replaces the commits with
tags, and it takes a pre-release when it is the newest tag.

The seven-day wait applies to the hooks only. The packages in `uv.lock` move to
their newest release right away, so the `uv-lock` hook can be at an older uv
release than `uv.lock` and `UV_VERSION`.

The pin protects against a tag that is moved in the hook repository. A pinned
hook still installs its tool from PyPI.

Dependabot opens a grouped pull request each month for each of:

- the GitHub Actions;
- the Docker base image;
- the hooks in `.pre-commit-config.yaml`, where it updates the commit and the
  comment of each pin together (the `pre-commit` updates).

Each of these updates waits seven days before it takes a release. Dependabot
security updates don't wait. Dependabot has no version updates for the Python
dependencies in `uv.lock`, for `UV_VERSION` or for the uv image in the
`Dockerfile`; those change with `make update-deps`, and a Dependabot security
update can change `uv.lock`. A Dependabot update of the hooks can move the
`uv-lock` hook to a newer uv release than `UV_VERSION`. Nothing compares these
versions.
