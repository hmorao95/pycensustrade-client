# Usage

## Discover, then fetch

{py:meth}`~census_trade.CensusTrade.endpoints` lists the six supported
endpoints (`imports/hs`, `exports/hs`, `imports/naics`, `exports/naics`,
`imports/enduse`, `exports/enduse`),
{py:meth}`~census_trade.CensusTrade.variables` lists an endpoint's variables,
and {py:meth}`~census_trade.CensusTrade.get_data` pulls monthly rows.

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
```

Long ranges are split into calendar-year requests; value, quantity, weight and
charge fields become numbers, and a parsed `date` column is added.
`countries_only=True` (or {py:func}`~census_trade.drop_aggregates` on a frame)
keeps individual partner countries, dropping regional groupings and totals.
{py:func}`~census_trade.add_freight_metrics` adds vessel FOB and CIF value per
kilogram, and containerized freight charges per kilogram and as a share of
value.

Any other predicate the API accepts can be passed through `predicates`, for
example `predicates={"DISTRICT": "13"}`.

## Tidy output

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

## Polars

`as_polars=True` returns a `polars.DataFrame` (tidy or not). polars is an
optional extra: `pip install "pycensustrade-client[polars]"`.

## Export and incremental updates

{py:meth}`~census_trade.CensusTrade.to_csv`,
{py:meth}`~census_trade.CensusTrade.to_excel`,
{py:meth}`~census_trade.CensusTrade.to_parquet` and
{py:meth}`~census_trade.CensusTrade.to_json` write a query straight to a file;
they accept `tidy=True` too.

```python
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
ct.to_parquet("coffee.parquet", "imports/hs", commodity="090111", level="HS6")
```

{py:meth}`~census_trade.CensusTrade.update_csv` keeps a CSV current: the first
run writes the whole extract; later runs fetch the query again and upsert on the
row key (`time` and the code columns, or in the tidy shape the dimension codes,
`variable` and `date`), so revised values overwrite stored ones, new months are
added, rows outside the new fetch are kept, and an unchanged file is left alone.
It returns the new and revised rows.
{py:meth}`~census_trade.CensusTrade.new_observations` returns the same delta
without a file. The update is wrapkit's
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

## Async

{py:class}`~census_trade.AsyncCensusTrade` (also `CensusTrade.AsyncAPI`) has the
same `endpoints`, `variables` and `get_data`, over
[httpx](https://www.python-httpx.org/). The yearly requests of one query run
concurrently, at most `max_concurrency` (default 4) at a time, behind the same
throttle (one request per second, shared with the sync client; see
"Request limits" below).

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

## Retries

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

## Logging

The library logs to the `census_trade` logger and stays silent until you attach
a handler. Requests (with status and timing), throttle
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
CLI quiet) or `error`. When a command fails, the short error is printed as
before and the full traceback goes to the log (visible with `--log-level debug`,
always kept in `--log-file`).

## Command line

The CLI is generated from the library with python-fire: every method is a
subcommand and every parameter a flag.

```bash
uv run pycensustrade-client endpoints
uv run pycensustrade-client variables imports/hs
uv run pycensustrade-client get-data imports/hs --commodity 090111 --level HS6 --start 2024-01 --end 2024-03 --countries-only
uv run pycensustrade-client to-csv coffee.csv --endpoint imports/hs --commodity 090111 --level HS6 --start 2014-01 --end 2024-12
uv run pycensustrade-client to-parquet coffee.parquet --endpoint imports/hs --commodity 090111 --level HS6
uv run pycensustrade-client get-data imports/hs --commodity 090111 --start 2024-01 --tidy
uv run pycensustrade-client update-csv coffee.csv --endpoint imports/hs --commodity 090111 --start 2024-01 --end 2025-12
```

A bare filename is written under `outputs/`. `--tidy` and `--countries-only`
work anywhere on the line.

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
