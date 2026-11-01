# Installation

Requires Python 3.10 or newer.

Clone the repository and install it with [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/hmorao95/census-trade-api.git
cd census-trade-api
uv sync
```

For `as_polars=True`, add the optional extra: `pip install "census-trade-api[polars]"`
(or `uv sync --extra polars`).

## API key

Live use needs a free Census API key. Register at
<https://api.census.gov/data/key_signup.html>, then make it available to the
client — either in the environment:

```powershell
$env:CENSUS_API_KEY = "your-key"   # PowerShell
```

```bash
export CENSUS_API_KEY="your-key"   # macOS or Linux
```

or by passing it explicitly:

```python
from census_trade import CensusTrade

ct = CensusTrade(api_key="your-key")
```

The Census API carries the key in the request URL, so the wrapper removes it
from every error message and from `urllib3`'s debug request logs. It is never
written to disk or used in a cache filename. The test suite does not need a key.
