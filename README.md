# pycensustrade-client
*This project is independent and not affiliated with or endorsed by the U.S. Census Bureau.*
*It was built to make research data extraction from the U.S. Census Bureau less burdensome and more reproducible: every request is rate-limited and logged.*

[![PyPI](https://img.shields.io/pypi/v/pycensustrade-client.svg)](https://pypi.org/project/pycensustrade-client/)
[![Downloads](https://static.pepy.tech/badge/pycensustrade-client/month)](https://pepy.tech/projects/pycensustrade-client)
[![GitHub release](https://img.shields.io/github/v/release/hmorao95/pycensustrade-client)](https://github.com/hmorao95/pycensustrade-client/releases)
[![CI](https://github.com/hmorao95/pycensustrade-client/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/pycensustrade-client/actions/workflows/ci.yml)
[![Docs](https://github.com/hmorao95/pycensustrade-client/actions/workflows/docs.yml/badge.svg)](https://github.com/hmorao95/pycensustrade-client/actions/workflows/docs.yml)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![zizmor](https://img.shields.io/badge/%F0%9F%8C%88-zizmor-white?labelColor=white)](https://zizmor.sh/)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](https://keepachangelog.com)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://opensource.org/licenses/MIT)

A small Python wrapper around the U.S. Census Bureau
[international trade API](https://www.census.gov/data/developers/data-sets/international-trade.html).
This product uses the Census Bureau Data API but is not endorsed or certified by
the Census Bureau (see [Data and terms](#data-and-terms)).

The Census publishes monthly U.S. merchandise trade by commodity, partner
country and mode of transport. For imports it reports, for each flow:
- the customs value, which excludes freight and insurance, so it is close to the
  free-on-board value;
- the import charges, the freight and insurance to the first U.S. port;
- the CIF value;
- the same values and the shipping weight for vessel, containerized-vessel and
  air shipments.

That makes it a direct source of freight costs and of origin against delivered
prices, good by good and country by country. This wrapper handles the API's
details:

- Lists the supported endpoints (`imports/hs`, `exports/hs`, `imports/naics`,
  `exports/naics`, `imports/enduse`, `exports/enduse`) and each endpoint's
  variables.
- Fetches monthly rows into a tidy `pandas` DataFrame: long ranges are split
  into calendar-year requests, value, quantity, weight and charge fields become
  numbers, and a parsed `date` column is added.
- Drops regional groupings and totals on request, keeping individual partner
  countries.
- Adds freight and unit-value measures to import data: vessel FOB and CIF value
  per kilogram, and containerized freight charges per kilogram and as a share of
  value.
- Exports to CSV, Excel, Parquet or JSON, from Python or the command line.
- Sends at most one request per second (see [Request limits](#request-limits)).
- Retries transient failures (rate limiting, 5xx, dropped connections) with
  exponential backoff.

You need a free Census API key: register at
<https://api.census.gov/data/key_signup.html>. The wrapper reads it from the
`CENSUS_API_KEY` environment variable or a constructor argument. The Census API
carries the key in the request URL, so the wrapper removes it from every error
message and from `urllib3`'s debug request logs. It is never written to disk.
Replaying a recorded wrapkit snapshot (`WRAPKIT_SNAPSHOT=replay`) needs no key.
Record one with wrapkit 0.11.3 or later: earlier versions store each answer as it
came, so an error page that quoted your key would keep it.

## Installation

```bash
uv add pycensustrade-client      # in a uv project
pip install pycensustrade-client  # or with pip
```

For `as_polars=True`, add the optional extra: `uv add "pycensustrade-client[polars]"` or
`pip install "pycensustrade-client[polars]"`.

Set your key for the session.

PowerShell:

```powershell
$env:CENSUS_API_KEY = "your-key"
```

macOS or Linux:

```bash
export CENSUS_API_KEY="your-key"
```

## Usage

```python
from census_trade import CensusTrade, add_freight_metrics

ct = CensusTrade()  # reads CENSUS_API_KEY

ct.endpoints()  # the six supported endpoints
ct.variables("imports/hs")  # every variable of an endpoint

# Monthly U.S. imports of green coffee (HS 0901.11), by partner country.
coffee = ct.get_data(
    "imports/hs",
    commodity="090111",
    level="HS6",
    start="2014-01",
    end="2024-12",
    countries_only=True,  # drop groupings such as the EU and the total
)

# Freight per kg and as a share of value, origin (FOB) and delivered (CIF) unit values.
coffee = add_freight_metrics(coffee)
coffee[["date", "CTY_NAME", "vessel_fob_per_kg", "container_charge_per_kg"]]

# One partner, chosen variables, written straight to a file.
ct.to_csv(
    "vietnam_coffee.csv",
    "imports/hs",
    variables=["CTY_NAME", "GEN_VAL_MO", "GEN_CHA_MO", "CNT_WGT_MO"],
    commodity="090111",
    level="HS6",
    country="5520",  # Vietnam
    start="2023-01",
    end="2024-12",
)
```

`start` and `end` name periods and both are inclusive. A month (`YYYY-MM`) is
that month; a year (`YYYY`) or quarter (`YYYY-Qn`) starts at its first month
and ends at its last, so `start="2023", end="2024"` (or `--start 2023 --end
2024` on the command line) covers January 2023 through December 2024, and
`end="2024-Q2"` runs through June 2024. `end` defaults to `start`, so
`start="2024"` alone is the whole of 2024.

Any other predicate the API accepts can be passed through `predicates`, for
example `predicates={"DISTRICT": "13"}`.

### Tidy output

`get_data` (and the writers, which forward their arguments) takes `tidy=True`
for a long frame: `date` (first day of the month), the dimensions `flow`
(`imports` / `exports`), `classification` (`hs`, `naics`, `enduse`),
`commodity_level`, `commodity_code`, `commodity_name`, `country_code`,
`country_name`, then any other code column the query added (lower-cased, such
as `district`), followed by `variable` (the measure id, e.g. `GEN_VAL_MO`),
`value` and `unit` (`USD` for values, charges and duties, `kg` for shipping
weights, the row's `UNIT_QY1` / `UNIT_QY2` for quantities). Codes stay text, so
`"0003"` and `"090111"` keep their zeros. The default output is unchanged.

```python
long = ct.get_data(
    "imports/hs", commodity="090111", start="2023-01", end="2024-12", tidy=True
)
```

### Polars

`as_polars=True` returns a `polars.DataFrame` (tidy or not). polars is an
optional extra: `pip install "pycensustrade-client[polars]"`.

### Incremental updates

`update_csv` keeps a CSV current: the first run writes the whole extract; later
runs fetch the query again and upsert on the row key (`time` and the code
columns, or in the tidy shape the dimension codes, `variable` and `date`), so
revised values overwrite stored ones, new months are added, rows outside the
new fetch are kept, and an unchanged file is left alone. It returns the new and
revised rows. `new_observations` returns the same delta without a file. The update is wrapkit's
`update_frame`, so the same extract has the same bytes on every run, sorted
like `get_data`'s rows. A period without rows (a month not published yet, say)
changes nothing. Use the same `tidy` setting, variables and `level` on every run:
a file in the other shape raises `ValueError`, and one with other columns
`wrapkit.incremental.SchemaChangeError`, instead of mixing rows.

The API returns the level only when you ask for it, and in the tidy shape
`commodity_level` is blank without it. Rows held with a level and fetched without
one (or the reverse) would count as new and be stored twice, so `update_csv` and
`new_observations` raise `ValueError` and say which `level` to pass. A tidy file
that earlier versions doubled this way is refused too: delete it and run
`update_csv` again over the whole period.

`LAST_UPDATE` and the `*_FLAG` variables, when you request them, are not part of
the row key. A changed flag counts as a revision; a changed `LAST_UPDATE` alone
does not, so the stored one can be older than the API's until a value changes.
A file that holds several rows for one key raises `ValueError` and is left as it
is: earlier versions stored each revision of such a query as an extra row. Delete
it and run `update_csv` again over the whole period.

```python
ct.update_csv(
    "coffee.csv", "imports/hs", commodity="090111", start="2024-01", end="2025-12"
)
delta = ct.new_observations(
    "coffee.csv", "imports/hs", commodity="090111", start="2024-01", end="2025-12"
)
```

### Parquet

`to_parquet` (and `to_csv`, `to_excel`, `to_json`) accept `tidy=True` too.

### Async

`AsyncCensusTrade` (also `CensusTrade.AsyncAPI`) has the same `endpoints`,
`variables` and `get_data`, over `httpx`. The yearly requests of one query run
concurrently, at most `max_concurrency` (default 4) at a time, behind the same
throttle (one request per second, shared with the sync client; see
[Request limits](#request-limits)).

```python
import asyncio

from census_trade import AsyncCensusTrade


async def main():
    async with AsyncCensusTrade(max_concurrency=4) as ct:
        return await ct.get_data(
            "imports/hs", commodity="090111", start="2010-01", end="2024-12"
        )


coffee = asyncio.run(main())
```

### Retries

Both clients retry transient failures: HTTP 429, 500, 502, 503 and 504,
connection errors and timeouts. They wait about 1s, 2s, 4s and 8s between
attempts (jittered by up to 20%, at most 30s each), or the number of seconds in a
`Retry-After` header on a 429 or 503 (waited out in full up to 120s; a
longer one is not retried and its answer becomes the error), for up to five
attempts in all. Other 4xx answers (a bad query, a bad key) fail at once. When
the retries run out, the usual `RuntimeError` is raised. Every attempt goes
through the throttle. Each retry is logged at
`WARNING` on the `census_trade` logger, without the key:

```text
Retrying GET imports/hs in 2.0s (attempt 3/5): HTTP 503
```

`max_retries` (default 4) sets the number of retries; `0` turns them off. The
retries are done by the client itself, so they also apply to a `session` (or
async `client`) you pass in; use `max_retries=0` if that session already
retries on its own.

```python
ct = CensusTrade(max_retries=2)  # three attempts at most
```

## Request limits

The Census Bureau publishes no request rate for its data API. Its
[query limits page](https://www.census.gov/data/developers/guidance/api-user-guide.Query_Limits.html)
(read 5 December 2026) names only the 50 variables per query and the key that
every data query needs. This client allows at most one request per second, its
own choice, defined as `census_trade.RATE_LIMIT`.

Both clients space network requests at least one second apart: yearly chunks,
async requests in flight, metadata calls and every retry all wait their turn.
All clients in one Python process, sync and async,
share that budget. There is no daily quota, so `QuotaExhausted` is never
raised.

`requests_per_second` can only slow the client down. `None` (the default) and
`0` mean one per second; asking for more raises `RateLimitError`:

```python
ct = CensusTrade(requests_per_second=0.5)  # one request every 2 s
CensusTrade(requests_per_second=5)  # RateLimitError
```

Separate processes are not coordinated: two scripts running at once each send
up to one request per second.

## Command line

```bash
uv run pycensustrade-client endpoints
uv run pycensustrade-client variables imports/hs
uv run pycensustrade-client get-data imports/hs --commodity 090111 --level HS6 --start 2024-01 --end 2024-03 --countries-only
uv run pycensustrade-client to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --start 2014-01 --end 2024-12
uv run pycensustrade-client to-parquet coffee.parquet --endpoint imports/hs --commodity 090111 --level HS6
uv run pycensustrade-client get-data imports/hs --commodity 090111 --start 2024-01 --tidy
uv run pycensustrade-client update-csv coffee.csv --endpoint imports/hs --commodity 090111 --start 2024-01 --end 2025-12
```

A bare filename is written under `outputs/`.

Codes keep their leading zeros and are passed on exactly as typed:
`--commodity 00000` (the end-use code for green coffee) stays `00000` and
`--country 0003` stays `0003`, with `--flag value`, `--flag=value` or
positionally.

## Variables worth knowing (imports)

| Variable | Meaning |
|---|---|
| `GEN_VAL_MO` | General imports, customs value (excludes freight and insurance) |
| `GEN_CHA_MO` | Import charges: freight and insurance to the first U.S. port |
| `GEN_CIF_MO` | Customs value plus import charges |
| `GEN_QY1_MO`, `UNIT_QY1` | Quantity and its unit (HS endpoints) |
| `VES_VAL_MO`, `VES_CHA_MO`, `VES_WGT_MO` | Vessel shipments: value, charges, weight (kg) |
| `CNT_VAL_MO`, `CNT_CHA_MO`, `CNT_WGT_MO` | Containerized-vessel shipments: value, charges, weight (kg) |
| `AIR_VAL_MO`, `AIR_CHA_MO`, `AIR_WGT_MO` | Air shipments: value, charges, weight (kg) |
| `CTY_CODE`, `CTY_NAME` | Partner country (four-digit Census code) |

A quantity can be missing where the value is known. The API then sends `0` and
marks it only in a second variable, `<quantity>_FLAG` (`GEN_QY1_MO_FLAG`,
`QTY_1_MO_FLAG`), which is `M` for a missing value and blank for a true zero. The
wrapper requests that flag with every quantity, returns a missing value (`NaN`, a
blank cell in a CSV) where it is `M`, and leaves the flag out of the result. Name
the flag in `variables` to get it as a column as well; in the tidy shape it then
stands on the rows of every measure, and speaks of its own quantity only.

Export endpoints report `ALL_VAL_MO` (value at the U.S. port) and the vessel,
container and air values and weights, without charges. Run `variables` for the
full list.

## Logging

The library logs to the `census_trade` logger and stays silent until you attach a
handler. Requests (with status and timing), throttle
sleeps and each yearly request go out at `DEBUG`; one summary line per fetch or
export goes out at `INFO`. The API key is never logged: it is left out of the
package's own lines, and masked as `***` in the URLs that `urllib3` logs.

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("census_trade").setLevel(logging.INFO)
```

On the command line, two flags work with any command (before or after it):

```bash
# Colored log lines on stderr; stdout keeps only the command's output
uv run pycensustrade-client get-data imports/hs --commodity 090111 --level HS6 --start 2024-01 --log-level info

# Also append a full DEBUG log with timestamps (bare names go to outputs/)
uv run pycensustrade-client to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --log-file census.log
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the short error is printed as before
and the full traceback goes to the log (visible with `--log-level debug`, always
kept in `--log-file`).

## Documentation

A Sphinx site (installation, usage, API reference, glossary and changelog) lives
in `docs/`. Build it locally with
`uv run --group docs sphinx-build docs docs/_build/html`, then open
`docs/_build/html/index.html`. CI builds it on every push and pull request and
keeps the HTML as a downloadable `docs-html` artifact of the run; it is not
deployed.

## Layout

<!-- docs-layout-start -->

The package follows the [layout shared by every wrapkit-based
wrapper](https://github.com/hmorao95/wrapkit#wrapper-layout): `client.py` is
the only module that makes HTTP requests and `cli.py` holds the command line
and its entry point `census_trade.cli:cli`.

```text
src/census_trade/
  __init__.py          Public package interface for `census_trade`.
  __main__.py          Run the `pycensustrade-client` command line with
                       `python -m census_trade`.
  cli.py               Command-line interface for `census_trade`, powered by
                       python-fire.
  client.py            Client and helpers for the U.S. Census Bureau
                       international trade API.
  endpoints.py         The supported Census trade endpoints and the predicate
                       each one filters on.
  incremental.py       Incremental CSV updates: compare a fresh pull with an
                       existing extract.
  parsing.py           Turn the API's array-of-arrays payload into typed pandas
                       (or polars) frames.
  periods.py           Month parsing and the yearly split of a `time` range.
  tidy.py              The tidy (`tidy=True`) shape: one row per date,
                       dimensions and measure.
  transforms.py        Public helpers that reshape a downloaded frame.
tests/
  __init__.py          Tests for the `census_trade` package.
  conftest.py          Shared pytest fixtures, and the fake session the module
                       tests share.
  test_cli.py          Tests for `census_trade.cli`: the Fire commands, code
                       arguments and CLI logging.
  test_client.py       Tests for `census_trade.client`: the sync client, key
                       handling and logging.
  test_features.py     Tests for tidy output, polars, incremental updates,
                       Parquet and the async client.
  test_incremental.py  Tests for `census_trade.incremental`: comparing a fresh
                       pull with an extract.
  test_init.py         Tests for the `census_trade` package surface and its
                       version metadata.
  test_parsing.py      Tests for `census_trade.parsing`: turning the payload
                       into a frame.
  test_periods.py      Tests for `census_trade.periods`: month parsing and the
                       yearly split.
  test_retries.py      Tests for the retry policy of `CensusTrade` and
                       `AsyncCensusTrade`.
  test_tidy.py         Tests for `census_trade.tidy`: the tidy shape's helpers.
  test_transforms.py   Tests for `census_trade.transforms`: `drop_aggregates`
                       and `add_freight_metrics`.
docs/                  Sphinx site.
```

<!-- docs-layout-end -->

## Development

See `AGENTS.md` for the quality gate (ruff, codespell, deptry,
interrogate, strict mypy, pytest and the docs build), which CI runs on every push. The tests use
a fake HTTP session and never call the API.

In a clone, `uv sync` uses Python 3.12, set in `.python-version` (uv downloads
it if needed). Python 3.12 is the minimum supported version.

## Citation

If you use this package, please cite it (see `CITATION.cff`):

> Morão, H. (2026). *pycensustrade-client* (version 0.5.0). https://github.com/hmorao95/pycensustrade-client

## Data and terms

The MIT License covers this code only, not the data.

Data: U.S. Census Bureau, International Trade API (<https://api.census.gov>).
This product uses the Census Bureau Data API but is not endorsed or certified by
the Census Bureau.

Use of the API falls under the Census Bureau's
[API terms of service](https://www.census.gov/data/developers/about/terms-of-service.html)
(revised 14 April 2026, read 5 December 2026):

- the notice above must appear prominently in any application that uses the API;
- the Census Bureau name may identify the source of the data, but may not imply
  endorsement of a product, service or entity;
- data may not be modified or misrepresented while the Census Bureau is named
  as the source;
- data may not be published in a way that identifies an individual person,
  household or business;
- the Census Bureau may limit or block use of the API.

The terms name no licence for the data, but the Census Bureau's catalogue does: it
lists every international trade dataset of the API under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/), a public domain
dedication (the `license` field of
[intltrade.json](https://api.census.gov/data/timeseries/intltrade.json), read
27 December 2026). Cite the data in the Census Bureau's [format](https://www.census.gov/about/policies/citation.html):

> U.S. Census Bureau, "<dataset title>", <vintage>, <API base URL>, accessed on
> <date>.

This project is not affiliated with the Census Bureau.
