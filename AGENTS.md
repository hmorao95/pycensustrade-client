# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`pycensustrade-client` is a small, typed Python wrapper around the U.S. Census
Bureau international trade timeseries API. It authenticates with an API key,
lists the trade endpoints and their variables, and pulls monthly imports and
exports into tidy pandas DataFrames (yearly request chunks, numeric conversion,
parsed dates), with freight and unit-value helpers, CSV/Excel/Parquet/JSON export
and a python-fire CLI.

Layout:

- `src/census_trade/`: the package.
  - `client.py`: `CensusTrade` and `AsyncCensusTrade` (built on wrapkit's
    `BaseClient` and `AsyncBaseClient`), `RATE_LIMIT` and the retry policy;
    the only module that makes HTTP requests.
  - `endpoints.py`: the supported endpoints and their code predicates.
  - `periods.py`: month parsing and the yearly split of a time range.
  - `parsing.py`: payload rows to typed frames, and polars conversion.
  - `transforms.py`: `drop_aggregates` and `add_freight_metrics`.
  - `tidy.py`: the tidy (`tidy=True`) shape.
  - `incremental.py`: the incremental CSV update helpers.
  - `cli.py`: the Fire CLI (`_Cli`, and `cli`, the console script's entry;
    `main` is the same function under its earlier name).
  - `__init__.py` re-exports and defines `__version__`; `__main__.py` enables
    `python -m census_trade`.
- `tests/`: network-mocked pytest suite (no API calls): `conftest.py` holds
  the shared fixtures and fake session, then one `test_<module>.py` per
  module, plus `test_features.py` (tidy, polars, incremental updates, async
  client) and `test_retries.py` (retries and the request limit).
- `outputs/`: default destination for CLI extracts (contents gitignored).
- `docs/`: Sphinx site (MyST Markdown pages, autodoc API reference); built by
  `.github/workflows/docs.yml` on every push and PR, uploaded as an artifact,
  not deployed. Build output (`docs/_build/`) is gitignored.

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
required from PyPI as `wrapkit>=0.11,<0.12` in `pyproject.toml`: the package
logger, CLI logging and the `main()` runner, polars conversion, the
CSV/Parquet/JSON writers and the Fire helpers. Fix shared bugs there, release a
new version, then raise the range here.

Both clients subclass `wrapkit.client.BaseClient` / `AsyncBaseClient`, which
provide the session (or `httpx.AsyncClient`) and its closing, the User-Agent,
the timeout, the throttle, the retries and the masking of the key. The
settings are class attributes on `_CensusBase`, the mixin both clients share:
the base URL, `RATE_LIMIT` (one request per second, a client choice: the
Census Bureau publishes none) under the throttle key `api.census.gov`, so sync
and async share one budget, the retry policy, `key_params = ("key",)` (the key
travels in the URL, so wrapkit masks it in log records and transport errors),
`response_encoding = None` and `force_user_agent = False` (a caller's session
that sets its own User-Agent keeps it, as before; each `__init__` sets
`user_agent` to `_USER_AGENT`). The documented hooks
keep the API's behaviour: `_resolve_key` (an empty `api_key` also falls back
to `CENSUS_API_KEY`), `_repr_fields` (`api_key=set|missing`), `_check` and
`_decode_json` (HTTP 204 or an empty body is "no rows"; errors and non-JSON
answers raise `RuntimeError` with the key removed; an error status without a
body is "no rows" too, with a warning). `_request` turns a
transport error into `RuntimeError` ("Request to the Census API failed").
`tests/conftest.py` lifts the limit (the classes' `rate_limit`) for tests that
do not request the `provider_limit` fixture. The wrapper keeps `_redact`, the
tidy reshaping (its `variable` column and sort order), the `new_observations`
helpers (their own key, NaN and CSV-reading rules; `update_csv` runs on
`wrapkit.incremental.update_frame` with the same key, compared columns and
sort order), `to_excel` (default sheet name; written in a folder made beside the
file and moved into place, never with `tempfile`, whose folders are private on
Windows), the missing quantities (`_plan`
requests `<quantity>_FLAG` with each quantity, `_assemble` blanks those marked
`M` and drops the flags the caller did not name)
and the code parser `_code_text` (it keeps codes as raw text).

## Setup

Managed with [uv](https://docs.astral.sh/uv/). One command:

```bash
uv sync
```

`.python-version` pins the local environment to Python 3.12, the minimum
supported version. CI runs the checks there by setting `UV_PYTHON` for the
job. Keep that variable. A `--python` flag on `uv sync` alone does not hold,
because the next `uv run` reads `.python-version` and rebuilds `.venv` on 3.12.

Run anything through `uv run` (the console script lives in `.venv`):

```bash
uv run pycensustrade-client endpoints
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

`pre-commit` runs the hooks in `.pre-commit-config.yaml`: `uvx pre-commit run
--all-files` (or `uvx pre-commit install` once, to run them on every commit).
Besides the file checks, ruff, codespell and mypy, they check
`pyproject.toml` (validate-pyproject), that `uv.lock` matches it (uv-lock) and
the workflows (zizmor, actionlint, check-github-workflows). mypy runs
through `uv run` at the locked version; every other hook is pinned to a commit
SHA. Update them with `uvx pre-commit autoupdate --freeze`, then set ruff and
codespell back to the versions in `uv.lock` if it moved them past those.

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
  point (`AsyncCensusTrade._request` for the async client), which sends it
  with wrapkit's `_send` (every attempt waits on the client's throttle; never
  add a request that bypasses it, and never raise the rate above
  `RATE_LIMIT`) and reads HTTP 204 (no rows) and error responses through the
  `_check` and `_decode_json` hooks. Responses are never stored on disk (the
  clients take no `cache_dir`). Tests stub `session.get` (an
  `httpx.MockTransport` client for async); never hit the network in tests.
- **Secrets**: the API key is never logged or written to a file. The Census API carries the key in
  the request URL, so every error message passes through `_redact`, and log
  records pass through the clients' `wrapkit.log.RedactFilter` (the `key`
  pattern plus every key a client uses, installed by `BaseClient` from
  `key_params`) on `census_trade`, `urllib3` and `httpx`. Keep it that way,
  and test it.
- **Line length**: formatter targets 88; `E501` allows up to 150.
- **Imports**: fire is never imported at module level: the wrapkit CLI
  helpers that `main()` calls (`run`, `set_parse_fns`) import it lazily.

## Writing for human readers

- Comments, docstrings, docs, changelog entries, commit messages and PR
  descriptions are for whoever reads them later, not for the agent session
  that wrote them. Write with that reader in mind.
- Write public text from the final code and from facts you checked. Lead with
  the behaviour a user sees, or the problem being fixed, then explain the
  implementation. Use the real names of functions, files and parameters.
- Leave out abandoned approaches, intermediate edits, the tools and local
  commands you ran, branch or draft status and the session's history, unless
  the reader needs them.
- A PR description says what changed and why. It does not repeat the checks CI
  runs, but it does mention what CI cannot show, such as a run against the live
  API or a decision about the provider's data terms.
- Keep existing comments that are still useful; edit them only when the change
  makes them wrong.
- Before finishing, reread every text you changed as someone with none of the
  session's context.

## Code review

- Review thoroughly: report bugs, regressions, missing or weak tests, unclear
  code, needless complexity and departures from this guide.
- Number the findings, order them from most to least severe, give the file and
  line of each and say whether it blocks the merge.
- Review the change itself. Leave pre-existing problems in untouched code out
  of it, and don't hold human authors to rules meant only for agents (such as
  committing as the repo owner).

## Tests

- Never hit the network. Stub `session.get` with the fake session in
  `tests/conftest.py` (`_FakeSession`, `_client`); a fake session needs a
  `headers` mapping and must accept the `headers` argument, as wrapkit sends
  the User-Agent with each request. `conftest.py` loads wrapkit's test
  fixtures (`pytest_plugins = ["wrapkit.testing"]`) for a fresh throttle
  history in every test.
- CLI tests drive fire directly: `fire.Fire(cli, command=[...])`.
- Add tests for every new behavior; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- A dependency used only at runtime by pandas (e.g. `openpyxl`, `pyarrow`) must
  be added to `[tool.deptry.per_rule_ignores] DEP002`, since it is not imported
  directly.

## Citation and data terms

Keep `CITATION.cff` and the README citation in step with each release (the
author e-mail is the GitHub no-reply address), and keep the README "Data and
terms" section true: the MIT License covers the code only, the Census Bureau's
API terms and non-endorsement notice are stated, and nothing that the Census
Bureau's terms forbid redistributing is committed or shipped in the package.

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`**,
     **`src/census_trade/__init__.py`** (`__version__`), the README citation line, and **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Publishing: a published GitHub release runs
  `.github/workflows/publish.yml` (`uv build` + `uv publish` via PyPI Trusted
  Publishing, no token), after checking that the tag, `pyproject.toml`,
  `CITATION.cff` and `__version__` versions agree. It can also be run by
  hand. The PyPI distribution is `pycensustrade-client`; wrapkit comes from
  PyPI. A Trusted Publisher and the `pypi` environment must exist before the
  first release.
- Workflow actions are pinned to commit SHAs (with the tag in a comment), and
  each workflow grants only `contents: read` unless a job needs more;
  Dependabot keeps the pins current.
