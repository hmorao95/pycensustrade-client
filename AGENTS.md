# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`census-trade-api` is a small, typed Python wrapper around the U.S. Census
Bureau international trade timeseries API. It authenticates with an API key,
lists the trade endpoints and their variables, and pulls monthly imports and
exports into tidy pandas DataFrames (yearly request chunks, numeric conversion,
parsed dates), with freight and unit-value helpers, CSV/Excel/Parquet/JSON export
and a python-fire CLI.

Layout:

- `src/census_trade/`: the package (`core.py` is the whole implementation;
  `__init__.py` re-exports; `__main__.py` enables `python -m`).
- `tests/`: network-mocked pytest suite (no API calls).
- `outputs/`: default destination for CLI extracts (contents gitignored).
- `docs/`: Sphinx site (MyST Markdown pages, autodoc API reference); built by
  `.github/workflows/docs.yml` on every push and PR, uploaded as an artifact,
  not deployed. Build output (`docs/_build/`) is gitignored.

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
pinned by git tag in `pyproject.toml`: the package logger and key redaction
filter, CLI logging and the `main()` runner, the `DEFAULT_CACHE_DIR` sentinel,
cache file names and the disk cache, polars conversion, the CSV/Parquet/JSON
writers and the Fire helpers. Fix shared bugs there, release a tag, then bump
the pin here. The request limit (`RATE_LIMIT`, one request per second, a
client choice: the Census Bureau publishes none), the throttles
(`Throttle`/`AsyncThrottle` keyed on `api.census.gov`, so sync and async share
one budget) and the retries (`get_with_retries`/`aget_with_retries`) come from
`wrapkit.http` too; `tests/conftest.py` lifts the limit for tests that do not
request the `provider_limit` fixture. The wrapper keeps `_redact`, the tidy
reshaping (its `variable` column and sort order), the incremental helpers
(their own key, NaN and CSV-reading rules), `to_excel` (default sheet name)
and the code parser `_code_text` (it keeps codes as raw text).

## Setup

Managed with [uv](https://docs.astral.sh/uv/). One command:

```bash
uv sync
```

`.python-version` pins the local environment to Python 3.12, the oldest version
that reads `.pth` files as UTF-8. On Windows, 3.10 and 3.11 read them in the
ANSI code page, so the editable install breaks when the clone's path has
non-ASCII characters and `import census_trade` fails. The supported floor is
still 3.10: CI runs the checks there by setting `UV_PYTHON` for the job. Keep
that variable. A `--python` flag on `uv sync` alone does not hold, because the
next `uv run` reads `.python-version` and rebuilds `.venv` on 3.12.

To test 3.10 or 3.11 locally, use a separate environment with `src` on the
path, e.g.
`UV_PROJECT_ENVIRONMENT=$LOCALAPPDATA/Temp/census-trade-api310 PYTHONPATH=src uv run -p 3.10 pytest`.

Run anything through `uv run` (the console script lives in `.venv`):

```bash
uv run census-trade endpoints
uv run python -m census_trade --help
```

Live use needs a free API key in the `CENSUS_API_KEY` environment variable
(register at https://api.census.gov/data/key_signup.html). The test suite does
not need one.

## Quality gate (must pass before every commit)

CI runs exactly these (the docs build in the separate `Docs` workflow); run
them locally first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run codespell src tests docs README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests         # docstring coverage >= 95%
uv run mypy                                             # strict
uv run pytest                                           # also checks pyproject == CITATION
uv run --group docs sphinx-build -W --keep-going -b html docs docs/_build/html   # docs build, warnings are errors
```

`uv run pytest` also enforces test coverage >= 96% (`fail_under` in
`[tool.coverage.report]`).

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

## Conventions

- **Docstrings**: verbose Google style: a summary line, an explanatory
  paragraph, then typed `Args:` / `Returns:` / `Raises:`. Every public and most
  private functions are documented; `interrogate` and the ruff `D`/`DOC` rules
  enforce this. Comment non-obvious lines.
- **Typing**: `mypy --strict` must pass; annotate everything. `from __future__
  import annotations` is on.
- **Exceptions**: assign the message to a `msg` variable, then `raise` (ruff
  `EM`). User-facing messages are fine.
- **HTTP**: every request goes through the single `CensusTrade._request` choke
  point (`AsyncCensusTrade._request` for the async client), which handles
  caching, throttling (every attempt waits on the client's throttle; never
  add a request that bypasses it, and never raise the rate above
  `RATE_LIMIT`), HTTP 204 (no rows) and error responses through the
  shared `_disk_cache` / `_decode` helpers. Tests stub `session.get` (an
  `httpx.MockTransport` client for async); never hit the network in tests.
- **Secrets**: the API key is never logged, written to a file, or included in a
  cache filename (the cache key strips it out). The Census API carries the key in
  the request URL, so every error message passes through `_redact`, and log
  records pass through `_REDACT_FILTER` (a `wrapkit.log.RedactFilter`: the `key`
  pattern plus registered keys) on `census_trade`, `urllib3` and `httpx`. Keep it
  that way, and test it.
- **Cache directory**: every client's `cache_dir` defaults to the
  `DEFAULT_CACHE_DIR` sentinel, which `_resolve_cache_dir` maps to
  `~/.cache/census_trade` when the client is built (never at import); `None` (or
  any falsy value) disables the disk cache. Internal code that wants no cache
  passes `cache_dir=None` (as the CLI's `--no-cache` does).
- **Line length**: formatter targets 88; `E501` allows up to 150.
- **Imports**: fire is never imported at module level: the wrapkit CLI
  helpers that `main()` calls (`run`, `set_parse_fns`) import it lazily.

## Tests

- Never hit the network. Stub `session.get` with the fake session in
  `tests/test_census_trade.py` (`_FakeSession`, `_client`).
- CLI tests drive fire directly: `fire.Fire(cli, command=[...])`.
- Tests never touch the real home directory: the autouse `home` fixture in
  `tests/conftest.py` points `Path.home()` at a fresh temporary directory for
  every test (request `home` to inspect it).
- Add tests for every new behavior; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- A dependency used only at runtime by pandas (e.g. `openpyxl`, `pyarrow`) must
  be added to `[tool.deptry.per_rule_ignores] DEP002`, since it is not imported
  directly.

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`**, the README
     citation line, and **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Publishing is manual: a published GitHub release no longer publishes to PyPI
  (the package is not on PyPI yet). Run the Publish workflow
  (`.github/workflows/publish.yml`: uv build + `uv publish` via PyPI Trusted
  Publishing, no token) by hand once a Trusted Publisher exists.
