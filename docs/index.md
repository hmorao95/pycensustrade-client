# pycensustrade-client

A small, typed Python wrapper around the U.S. Census Bureau
[international trade API](https://www.census.gov/data/developers/data-sets/international-trade.html).
This product uses the Census Bureau Data API but is not endorsed or certified by
the Census Bureau.

The Census publishes monthly U.S. merchandise trade by commodity, partner
country and mode of transport. For imports it reports, for each flow, the
customs value (which excludes freight and insurance, so it is close to the
free-on-board value), the import charges (freight and insurance to the first
U.S. port), the CIF value, and the same values and the shipping weight for
vessel, containerized-vessel and air shipments. That makes it a direct source
of freight costs and of origin against delivered prices, good by good and
country by country.

The wrapper lists the supported endpoints and their variables, fetches monthly
rows into tidy [pandas](https://pandas.pydata.org/) DataFrames (long ranges are
split into calendar-year requests, numeric fields become numbers, a parsed
`date` column is added), drops regional groupings on request, adds freight and
unit-value measures, and exports to CSV, Excel, Parquet or JSON — with
throttling, retries, a synchronous and an asynchronous client, and a
[python-fire](https://github.com/google/python-fire) command-line interface.

```python
from census_trade import CensusTrade, add_freight_metrics

ct = CensusTrade()  # reads CENSUS_API_KEY

# Monthly U.S. imports of green coffee (HS 0901.11), by partner country.
coffee = ct.get_data(
    "imports/hs",
    commodity="090111",
    level="HS6",
    start="2014-01",
    end="2024-12",
    countries_only=True,  # drop groupings such as the EU and the total
)
coffee = add_freight_metrics(coffee)
```

## Data and terms

The MIT License covers this code only, not the data. The data come from the U.S.
Census Bureau, whose
[catalogue](https://api.census.gov/data/timeseries/intltrade.json) lists them
under [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). Use of the
API falls under its
[terms of service](https://www.census.gov/data/developers/about/terms-of-service.html);
see the README section "Data and terms" for the conditions and the citation
format.

```{toctree}
:maxdepth: 2
:caption: Guide

installation
usage
```

```{toctree}
:maxdepth: 2
:caption: Reference

layout
api
glossary
changelog
```
