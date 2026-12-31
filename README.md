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
every package in `uv.lock` and every hook to its newest release that is at
least seven days old. It also sets `UV_VERSION` in the workflows and the uv
image in the `Dockerfile` to the newest uv release that is at least seven days
old, which is the one it has just locked in `uv.lock`.

The packages that Rubin Observatory publishes are exempt from this wait, so
`make update-deps` takes their newest release. They are listed in the
`UV_COOLDOWN_EXEMPT` variable of the `Makefile`: rubin-squarebot, safir,
safir-logging and templatekit. To exempt another package, add its name to that
variable.

Because of the wait, a package whose locked release is less than seven days
old moves back to an older release when you run `make update-deps`, unless the
package is exempt. This can happen to a release that a Dependabot security
update has just locked. To take the newer release of that package again, run
`uv lock --upgrade-package <name>` after `make update-deps`.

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

The pin protects against a tag that is moved in the hook repository. A pinned
hook still installs its tool from PyPI.

Dependabot opens a grouped pull request each month for each of:

- the GitHub Actions;
- the Docker base image;
- the dependencies that `pyproject.toml` names, which it updates together with
  `uv.lock` (the `uv` updates);
- the hooks in `.pre-commit-config.yaml`, where it updates the commit and the
  comment of each pin together (the `pre-commit` updates).

Each of these updates waits seven days before it takes a release, like
`make update-deps`. Dependabot security updates don't wait.

Dependabot doesn't update these:

- A package that is only in `uv.lock`, and not named in `pyproject.toml`. It
  changes with `make update-deps` or with a Dependabot security update.
- `UV_VERSION` in the workflows and the uv image in the `Dockerfile`. A
  Dependabot pull request can raise the `uv` pin in `uv.lock`, or the version
  of the `uv-lock` hook, past the uv version that the workflows install.
  Nothing compares these versions, and the next `make update-deps` updates all
  of them.
