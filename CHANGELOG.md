# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

### Documentation

- The README and the docs name the licence of the data: the Census Bureau's
  catalogue lists the international trade datasets under CC0 1.0.

## [0.5.0] - 2026-12-26

### Files to correct or fetch again

- **Quantities.** Any file made by an earlier version with `GEN_QY1_MO`,
  `QTY_1_MO` or another quantity (the default variables of `imports/hs` and
  `exports/hs` include one) can hold a `0` where the Census Bureau has no
  quantity. The rows to suspect are those with quantity 0 and a positive value.
  `new_observations(file, ...)` with the query of the file over its whole period
  returns the rows to correct, their quantity missing (with any other revision),
  and `update_csv` over the whole period corrects a CSV in place. An update over
  the latest months only leaves the earlier zeros. Fetch Excel, Parquet and JSON
  files again. Averages, counts and unit values change; a sum changes only where
  missing values are not skipped (pandas skips them, `sum()` in R does not).
- **Tidy files updated once with and once without `level`** hold every
  observation of the months fetched both ways twice: `commodity_level` is filled
  in some rows and blank in others of the same commodity, country and variable.
  `update_csv` now recognises them. Delete the file and run `update_csv` again
  over the whole period.
- **Snapshots** recorded with 0.4.0 for a query with a quantity: the request now
  names the flag too, so replaying them raises `SnapshotMiss`. Record them again.

### Fixed

- A quantity that the API marks as missing came back as `0`, in both shapes. The
  API sends `0` for it and says so only in `<quantity>_FLAG` (`M`), which the
  client did not request. It now requests the flag with every quantity and
  returns a missing value where it is `M`; a true zero stays `0`. The flag is not
  added to the columns, so files made before can still be updated, and a flag you
  name in `variables` is returned as before. Only the two HS endpoints have
  quantities, and both have a flag for each; the queries of the others are
  unchanged. A column of quantities with a missing value is `float64` instead of
  `int64`. A CSV then writes `250.0` for `250` in the whole column, once; only the
  corrected rows count as revised. If the list of variables leaves no room for the
  flags within the API's 50, a warning names the quantities that are not checked.
  Another warning is logged if two rows differ only in a flag that is not
  returned. All versions so far are affected.
- `update_csv` in the default shape raised an error on a good file when the API
  had no rows for the period asked for, such as a month not published yet. With
  more than one month in the file the message (since 0.4.0) said to delete it.
  Such a run now changes nothing and returns no rows. If you deleted a file for
  this message, run `update_csv` over its whole period.
- `update_csv` whose first run found no rows left a header without `time` (and
  without `COMM_LVL` and other filters), and every later run that found rows
  failed with `SchemaChangeError` (since 0.4.0). A file with a header only now
  counts as not there yet, so the next run with rows fills it; the headers left
  by 0.4.0 need not be deleted.
- `get_data` without rows returns the same columns as with rows: the filters and
  `time` were left out in the default shape.
- With `tidy=True`, `update_csv` run once with and once without `level` stored
  every observation twice (since 0.2.0), and `new_observations` called every row
  new. Both now raise `ValueError` before anything is written.
- `update_csv` on a file with another code column (made with `DISTRICT` and
  updated without it, say) could say that the file held repeated rows and should
  be deleted. It now raises `SchemaChangeError`, which names the columns that
  differ, and no longer suggests an option that `update_csv` does not take.
- An error status with an empty body is still read as "no rows", and `update_csv`
  then changes nothing. A warning now says so, as it can be an outage.
- Replaying a wrapkit snapshot no longer needs an API key, in Python, with the
  async client and on the command line. A request that the snapshot does not hold
  is a short error on the command line, not a traceback.
- The `RuntimeError` for an answer that is not JSON no longer keeps the parser's
  error as its context. That error holds the whole answer, which can quote the
  API key; no message or log showed it.
- Error messages mask the key before they are cut at 300 characters (a key at the
  cut was shown in part), also where the answer writes it as a URL does, and each
  line of a key pasted with a line break.
- `to_excel` writes the workbook beside the destination and moves it into place,
  so a write that fails leaves an earlier file as it was. It used to lose it. The
  workbook has the access rights of its folder. A folder where files may be
  changed but not created is now refused with `PermissionError`. A frame with more
  rows than an Excel sheet holds raises `ValueError`, which names `to_csv` and
  `to_parquet`.

### Changed

- `uv.lock` moves wrapkit from 0.11.0 to 0.11.8. The required range is unchanged.

## [0.4.0] - 2026-12-24

### Changed

- **Breaking:** renamed to `pycensustrade-client` (was `census-trade-client`):
  the distribution (`pip install pycensustrade-client`, extra
  `pycensustrade-client[polars]`), the console command
  (`pycensustrade-client`, was `census-trade`) and the repository
  (`hmorao95/pycensustrade-client`; the old URL redirects). The old
  distribution name and the old `census-trade` command stop working; install
  under the new name. The import package (`import census_trade`), its logger,
  its public imports and the `CENSUS_API_KEY` variable are unchanged. The
  User-Agent now names `pycensustrade-client`.
- `update_csv` runs on wrapkit's shared update, `update_frame`, instead of
  this package's own merge and `DataFrame.to_csv`. What it adds, keeps and
  returns is unchanged, and so are its log lines, the CLI's status line and
  the `ValueError` for a file in the other shape, but:
  - the CSV is written through `wrapkit.io.write_frame`, so the same extract
    has the same bytes on every run and operating system (`\n` line endings),
    and the first run writes it in the stored order (by date and codes, or in
    the tidy shape by the dimensions and date) instead of the fetch order;
  - a stored file with other columns (another `variables` list) raises
    `wrapkit.incremental.SchemaChangeError` instead of being merged into a
    mixed file.
- Require wrapkit 0.11 (`wrapkit>=0.11,<0.12`). Every answer the client
  receives is now recorded with its time and hashes, and the client can record
  and replay snapshots; files written through `wrapkit.io.write_frame` are now
  the same bytes on every run and OS (CSV with `\n` line endings).
- Every import carries a comment on what the module uses it for, and every
  docstring summary starts with "This module", "This class", "This method" or
  "This function".
- Require wrapkit 0.9 (`wrapkit>=0.9,<0.10`).
- Require wrapkit 0.8 (`wrapkit>=0.8,<0.9`).
- `CensusTrade` and `AsyncCensusTrade` are built on wrapkit's `BaseClient` and
  `AsyncBaseClient` (`wrapkit.client`, wrapkit 0.7), which now provide the
  session handling, the User-Agent, the timeout, the throttle (still one
  request per second, `RATE_LIMIT`, shared by both clients), the retries and
  the masking of the key in log records and transport errors. The
  constructors, methods, return values, exceptions and their messages, log
  lines, `repr` and the CLI are unchanged; responses are still never stored on
  disk. Small differences:
  - the package User-Agent is sent with each request instead of being set on
    the session the client makes; a `session` (or async `client`) passed in
    that sets its own User-Agent keeps it, but one that does not (and so
    would send `python-requests/...` or `python-httpx/...`) now sends the
    package's;
  - `CensusTrade` can be used as a context manager and has `close()`, which
    closes a session the client created; its `session` is now a read-only
    property, and both clients gain `user_agent`, `retries` and `base_url`
    attributes (`AsyncCensusTrade` also a `session` property);
  - `AsyncCensusTrade` creates its `httpx.AsyncClient` (which follows
    redirects) with the object instead of on first use, and once closed by
    `aclose()` or `async with` the object cannot send again (it used to open a
    new client).
- Require wrapkit 0.7 (`wrapkit>=0.7,<0.8`).
- Require wrapkit 0.6 (`wrapkit>=0.6,<0.7`), whose `write_frame`
  refuses Excel output to a `.xls` name instead of writing an `.xlsx`
  workbook under it.
- Code moved to the standard wrapper layout: `census_trade/core.py` is split
  into `client.py` (both clients, key redaction, retries and every HTTP
  request), `endpoints.py`, `periods.py`, `parsing.py`, `transforms.py`
  (`drop_aggregates`, `add_freight_metrics`), `tidy.py`, `incremental.py` and
  `cli.py` (the Fire CLI). The console script now targets
  `census_trade.cli:cli`; `census_trade.main` is the same function. The
  package now also defines `__version__`. Public imports from `census_trade`
  and the `census-trade` command are unchanged.
- Renamed to `census-trade-client` (was `census-trade-api`): the PyPI distribution and the repository (and the console command, where it carried the old name). The import package is unchanged.
- Published to PyPI as `pycensustrade-client`; wrapkit now comes from PyPI
  (`wrapkit>=0.5,<0.6`).
- **Breaking:** Python 3.12 is now the minimum supported version (3.10
  reached end of life in October 2026); 3.10 and 3.11 users keep 0.3.3, the
  last release that supports them.
- Lock refreshed; soupsieve 4.x (security fixes).
- The author e-mail in `pyproject.toml` and `CITATION.cff` is now the GitHub
  no-reply address.
- README: the "License" section becomes "Data and terms". It says the MIT
  License covers the code only, adds the notice the Census Bureau's API terms
  require ("This product uses the Census Bureau Data API but is not endorsed or
  certified by the Census Bureau."), also near the top of the README and the
  docs home page, and lists the terms' conditions and the citation format.
- Both clients now send at most one request per second, a hard ceiling. The
  Census Bureau publishes no request rate; this is the client's own choice,
  stated as `census_trade.RATE_LIMIT` and in the new README section "Request
  limits". The default `requests_per_second` goes from 5 to `None`, which now
  means one per second; `None` and `0` no longer turn the throttle off, a
  slower rate is still allowed, and a faster one raises `RateLimitError`
  (exported from the package) when the client is built.
- Every client in a process, sync and async, now shares one request budget.
  The async client queues its concurrent requests behind that throttle instead
  of booking its own slots; `max_concurrency` still caps requests in flight.
- A numeric `Retry-After` on a 429 or 503 is now waited out in full up to
  120 s (it was cut to 30 s); a longer one is not retried, and its answer is
  raised as the usual `RuntimeError`.
- wrapkit is now pinned at
  [v0.3.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.3.1) (was
  v0.2.10). The clients use its `RateLimit`, `Throttle`/`AsyncThrottle` and
  retry helpers in place of their own copies; the retry log lines are
  unchanged.

- Contributor tooling: `CLAUDE.md` now only points to `AGENTS.md`, which gains
  guidance on writing for human readers and on code review. New pre-commit
  hooks check `pyproject.toml`, the `uv.lock` sync and the workflows; every
  hook is pinned to a commit SHA. Added `.gitattributes` (LF line endings),
  `.editorconfig` and a pull request template.
- CI also runs the tests on Python 3.13 (a `test` job on 3.12 and 3.13), so
  every Python version the classifiers claim is tested.
- The API reference no longer lists the client's settings attributes: the
  `:exclude-members:` lines are now the one the `wrapkit.client` module
  docstring recommends.

### Removed

- **Breaking:** the on-disk response cache is gone. `CensusTrade` and
  `AsyncCensusTrade` no longer take `cache_dir` or `cache_ttl_hours` and no
  longer have the `cache_dir` and `cache_ttl_seconds` attributes; the
  `census_trade.DEFAULT_CACHE_DIR` constant and the CLI's `--no-cache` flag are
  removed. Every call now goes to the API, so repeating a query repeats its
  requests. The extra requests still go through the strict one-request-per-second
  throttle (`RATE_LIMIT`, from wrapkit's `Throttle`), shared by every client in
  the process. Nothing is written to `~/.cache/census_trade` any more; that
  folder, left over from earlier versions, can be deleted by hand.

### Fixed

- `update_csv` and `new_observations` no longer treat `LAST_UPDATE` and the
  `*_FLAG` variables (such as `GEN_QY1_MO_FLAG`) as part of the row key, in
  either shape. With one of them in `variables`, a revision that changed it was
  stored as a second row for the same country, commodity and month, so sums
  counted that month twice. The revised row now replaces the stored one. A
  changed flag counts as a revision; a changed `LAST_UPDATE` alone does not.
  The default variables include neither, so files made with them are fine.
- `update_csv` raises a `ValueError` for a stored file that already holds such
  repeated rows, and leaves it untouched. Delete the file and run `update_csv`
  again over the whole period to get one row per key.
- wrapkit v0.2.10 (pinned before v0.3.0): a cached answer whose file time is
  ahead of the clock is now fetched again instead of being served as fresh.

### Security

- The GitHub Actions workflows pin every action to a commit SHA, check out
  without persisting the token, and grant only read access except where a job
  needs more (PyPI publishing). Dependabot waits seven days before proposing a
  new release.
- `CensusTrade.to_excel` stored text that starts with `=` as a live Excel
  formula, so a value from the API such as `=HYPERLINK(...)` would run when the
  workbook was opened. Such text, in cells and headers, is now stored as text.
  The workbook is written with openpyxl; the sheet name (`Sheet1`), the missing
  index and the `ValueError` for a non-Excel suffix such as `.xls` are as
  before.
- wrapkit is now required at `>=0.5,<0.6` (was `>=0.4,<0.5`), for the fixes
  in its 0.4.1 release: the CLI's console and `--log-file` handlers mask keys
  in records from child loggers of `census_trade` too, and an unexpected error
  in a CLI command prints its traceback with the key masked and exits with
  code 1, where Python's own handler printed it unmasked.

## [0.3.3] - 2026-11-18

### Fixed

- `update_csv` run in the other shape than the stored CSV (a file built
  with `tidy=True` updated without it, or the reverse) silently destroyed
  the file: the stored rows collapsed into a handful of mixed rows (a
  35-row tidy file became 6). It now raises a `ValueError` naming the
  file's shape before the file is touched; `new_observations` with a CSV
  path checks the same.
- The default `get_data` variables now include the endpoint's commodity
  code (`I_COMMODITY`, `E_COMMODITY`, `NAICS`, `I_ENDUSE`, `E_ENDUSE`),
  appended as the last requested column. The API returns a code only when
  it is requested or used as a filter, so a query without `commodity`
  (by `level`, say) returned rows of different commodities with nothing to
  tell them apart, and `update_csv` merged them into one (two HS2 chapters
  for one partner became one row). `update_csv` and `new_observations` also
  now raise a `ValueError`, before writing anything, when fetched rows share
  a key, as a custom `variables` list without the commodity code can still
  cause.
- On Windows, a clone whose path has non-ASCII characters (such as
  `C:\Users\João\...`) left `census_trade` unimportable when `uv sync` built
  the environment on Python 3.10 or 3.11, which read the editable install's
  `.pth` file in the ANSI code page. The development environment now defaults
  to Python 3.12 (`.python-version`), which reads it as UTF-8. CI still runs
  the checks on 3.10. The README gives workarounds for 3.10 and 3.11.

### Security

- wrapkit is now pinned at
  [v0.2.9](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.9) (was
  v0.2.6), which brings these fixes:
  - The API key is now also masked in records from `urllib3.connection`,
    `urllib3.poolmanager` and `httpcore` (under httpx). urllib3 logs the full
    request URL, key included, at WARNING when a response's headers fail to
    parse, and httpcore logs response headers at DEBUG. Those loggers were
    not covered, so a script or notebook with root log handlers could log the
    key in clear.
  - Cache entries are written through a temp file created exclusively under a
    random name, owner-only on POSIX. Another account that can write the
    cache directory can no longer redirect the write to another file. An
    entry that is not a regular file is ignored.
  - The CLI's one-line error message is masked by wrapkit too. census-trade
    already masked the key in its own errors, so this is a second layer; the
    output is unchanged.
  - Also from v0.2.8:
    - With `--log-file`, the traceback of a failed command now has the same
      secrets masked as the log lines. It used to show them: an error that
      quotes the request URL carried the key.
    - A cache lifetime of 0 now always refetches. An entry written a moment
      earlier could still be served when its file time was a hair ahead of
      the clock.
    - `--out ./data.csv` now writes to the current directory, as a path with
      a folder should; it used to land in `outputs/data.csv`.

## [0.3.2] - 2026-11-04

### Fixed

- `update_csv` no longer reports a revision and rewrites the file on every
  run when a row has a blank text field such as `UNIT_QY1`. The blank came
  back from the stored CSV as missing and was compared as a change; blank
  and missing now compare equal, so an unchanged rerun leaves the file alone.
  Reading the stored CSV back also keeps codes and names such as `"NA"`
  or `"NULL"` as text (they were read as missing, so the next run added
  those rows again as duplicates); only a blank cell counts as missing.
- wrapkit is now pinned at v0.2.6 (was v0.2.1), which brings these fixes:
  - A cache entry left half-written by a crash is fetched again instead of
    raising.

## [0.3.1] - 2026-11-03

### Changed

- `.gitignore` now also ignores LaTeX build files (`*.aux`, `*.log`,
  `*.synctex.gz`, `*.fdb_latexmk` and the like) and Jupyter checkpoints
  (`.ipynb_checkpoints/`). No change to the package.

## [0.3.0] - 2026-11-03

### Changed

- wrapkit pin moved from v0.2.0 to [v0.2.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.1):
  log lines mask registered secrets longest first, so a secret that
  contains another is never masked in pieces. No other change here.
- The shared plumbing now comes from
  [`wrapkit`](https://github.com/hmorao95/wrapkit) v0.2.0, a new runtime
  dependency installed from GitHub by tag: the package logger and key
  redaction filter, CLI logging (`--log-level`, `--log-file`), the `main()`
  runner, the `DEFAULT_CACHE_DIR` sentinel, cache file names and the disk
  cache, polars conversion, the CSV/Parquet/JSON writers, the `outputs/`
  routing and the Fire helpers (`--no-cache` binding, code parsing). `fire`
  and `colorlog` arrive through it. The public API, outputs, cache file names
  and messages are unchanged.
- `--tidy` and `--countries-only` now work anywhere on the command line, like
  `--no-cache`: a bare flag no longer takes the next word as its value, so
  `census-trade get-data --tidy imports/hs` works. Switch a flag off with
  `--tidy=False` or `--notidy`; `--tidy False` (with a space) no longer does.
- `pre-commit` is no longer a dev dependency: run the hooks with
  `uvx pre-commit` (for example `uvx pre-commit install`). This drops
  `virtualenv` and `filelock` from `uv.lock`; filelock has no patched release
  for Python 3.10.
- The manual Publish workflow's version check (tag = pyproject = CITATION) now runs
  when the workflow is started from a release tag; it was tied to release events,
  which no longer trigger the workflow.

## [0.2.0] - 2026-11-01

### Added

- Documentation site under `docs/` (Sphinx with the PyData theme and MyST
  Markdown): installation, usage, an autodoc API reference, a glossary and the
  changelog. `.github/workflows/docs.yml` builds it on every push and pull
  request with warnings as errors and uploads the HTML as a `docs-html`
  artifact; it is not deployed. A `docs` dependency group provides Sphinx, the
  theme and MyST; build locally with
  `uv run --group docs sphinx-build docs docs/_build/html`.
- CLI flag `--no-cache`, accepted before or after any command, to skip the
  on-disk response cache. By default the CLI still caches in
  `~/.cache/census_trade`.
- Retries with exponential backoff, in both clients: HTTP 429, 500, 502, 503
  and 504, connection errors and timeouts are retried after about 1s, 2s, 4s and
  8s (jittered, capped at 30s; a numeric `Retry-After` on 429/503 is honoured,
  also capped), for up to five attempts. Other 4xx answers are never retried,
  and exhausted retries raise the same `RuntimeError` as before. New
  `max_retries` argument (default 4; 0 disables) on `CensusTrade` and
  `AsyncCensusTrade`. Each retry is logged at WARNING on the `census_trade`
  logger, without the key; every attempt goes through the throttle, and only
  successful answers are cached.
- Opt-in `tidy=True` on `get_data` (forwarded by the writers; CLI `--tidy`): a
  long frame of `date`, the dimensions `flow`, `classification`,
  `commodity_level`, `commodity_code`, `commodity_name`, `country_code`,
  `country_name` (plus any other code column, e.g. `district`), `variable`,
  `value` and `unit`. The default output is unchanged.
- Opt-in `as_polars=True` on `get_data`, returning a polars DataFrame; polars is
  an optional extra (`census-trade-api[polars]`).
- `CensusTrade.update_csv` and `CensusTrade.new_observations`: upsert new and
  revised rows into a CSV (or return them), in the default or the tidy shape;
  CLI `update-csv`.
- `AsyncCensusTrade` (also `CensusTrade.AsyncAPI`), an async client over `httpx`
  with `endpoints`, `variables` and `get_data`; the yearly requests of a query
  run concurrently, at most `max_concurrency` (default 4) at a time, behind the
  same throttle, and share the sync client's disk cache. `httpx` is now a
  runtime dependency, and the key redaction filter also sits on its logger
  (which logs request URLs, key included, at INFO).

- Logging: the library now logs to the `census_trade` logger (silent by default
  via a `NullHandler`). Requests with status and timing, cache hits and expiries,
  throttle sleeps and each yearly request are logged at DEBUG; a summary per
  fetch and export at INFO.
- CLI flags `--log-level` (colored console output on stderr, via `colorlog`) and
  `--log-file` (appends a full DEBUG log with timestamps), accepted with any
  command. On a failed command the traceback goes to the log.

### Changed

- **Behaviour change:** `cache_dir=None` now disables the on-disk cache (it
  used to mean the default `~/.cache/census_trade` directory); omit the argument or
  pass the new `DEFAULT_CACHE_DIR` for the default. `""` still disables the
  cache, and calling `CensusTrade()` / `AsyncCensusTrade()` with no `cache_dir` caches in
  `~/.cache/census_trade` as before. `DEFAULT_CACHE_DIR` is exported from the
  package; the home directory is looked up when a client is built, not at
  import.
- The key redaction filter now also sits on the package logger, masks any
  `key=<value>` query parameter by pattern (even for a key no client has
  registered), and registers the key when the client is created. Keys shorter
  than 8 characters are no longer masked as plain text, so they cannot mangle
  unrelated words; they are still masked inside URLs.
- The filter also sits on `urllib3.util.retry`, which logs the full request URL
  (key included) when a request is retried or given up on.
- CI fails when test coverage drops below 96%: `fail_under = 96` in
  `[tool.coverage.report]`, which `uv run pytest` enforces (coverage was
  98.84% when the threshold was set).

### Fixed

- `start` and `end` (library and CLI) now accept a year (`YYYY`) or quarter
  (`YYYY-Qn`) as well as a month, read as whole periods: a start is the
  period's first month and an end runs through its last month, inclusive.
  Before, anything but `YYYY-MM` raised, so `--end 2024` failed (Fire turns
  it into the int 2024); now it covers 2024-01 through 2024-12, and
  `start="2024"` alone fetches the whole year. `YYYY-MM` bounds are
  unchanged.
- CLI: `--commodity` and `--country` reach the API exactly as typed. python-fire
  parsed them as Python literals, so an all-zero code such as the end-use code
  `00000` (green coffee) became `0` and the query returned no rows.

## [0.1.1] - 2026-10-26

### Security

- The API key is now also removed from `urllib3`'s DEBUG request logs. A filter
  on the `urllib3.connectionpool` logger replaces any registered key with `***`;
  the records themselves are kept.

## [0.1.0] - 2026-10-26

### Added

- `CensusTrade`: a client for the Census international trade timeseries API.
  - Endpoints: `imports/hs`, `exports/hs`, `imports/naics`, `exports/naics`,
    `imports/enduse` and `exports/enduse` (`endpoints()`).
  - `variables(endpoint)` reads an endpoint's public variable metadata (no key
    needed).
  - `get_data()` fetches monthly rows by commodity code, classification level,
    partner country and further predicates. It splits the month range into
    calendar-year requests, converts value, quantity, weight and charge fields to
    numbers, adds a parsed `date` column and can drop regional aggregates.
  - `to_csv`, `to_excel`, `to_parquet` and `to_json` writers.
  - On-disk response cache (24-hour TTL) and a client-side request throttle.
- `add_freight_metrics()`: vessel FOB and CIF value per kilogram, vessel charge
  share, and containerized charges per kilogram, charge share and value share.
- `drop_aggregates()`: keeps individual partner countries.
- A python-fire command-line interface (`census-trade`): `endpoints`,
  `variables`, `get-data`, `to-csv`, `to-parquet`.
- The API key is read from `CENSUS_API_KEY` or the constructor. It is never
  logged, written to disk or used in a cache filename, and it is removed from
  every error message, since the Census API carries it in the request URL.

[Unreleased]: https://github.com/hmorao95/pycensustrade-client/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/hmorao95/pycensustrade-client/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/hmorao95/pycensustrade-client/compare/v0.3.3...v0.4.0
[0.3.3]: https://github.com/hmorao95/pycensustrade-client/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/hmorao95/pycensustrade-client/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/hmorao95/pycensustrade-client/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/hmorao95/pycensustrade-client/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/hmorao95/pycensustrade-client/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/hmorao95/pycensustrade-client/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/hmorao95/pycensustrade-client/releases/tag/v0.1.0
