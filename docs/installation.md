# Installation

Requires Python 3.12 or newer.

Install from PyPI with [uv](https://docs.astral.sh/uv/) or pip:

```bash
uv add pycensustrade-client      # in a uv project
pip install pycensustrade-client  # or with pip
```

For `as_polars=True`, add the optional extra:
`pip install "pycensustrade-client[polars]"` (or `uv sync --extra polars`).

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
written to disk. The test suite does not need a key.
