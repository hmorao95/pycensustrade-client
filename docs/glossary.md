# Glossary

```{glossary}
endpoint
  One of the six international trade timeseries the client supports:
  `imports/hs`, `exports/hs`, `imports/naics`, `exports/naics`,
  `imports/enduse` and `exports/enduse`, each a trade flow crossed with a
  commodity classification. See {py:meth}`~census_trade.CensusTrade.endpoints`.

variable
  A field an endpoint can return, such as `GEN_VAL_MO` (customs value) or
  `CTY_NAME` (partner country). See
  {py:meth}`~census_trade.CensusTrade.variables` for an endpoint's full list.

HS
  The Harmonized System commodity classification, used by the `imports/hs` and
  `exports/hs` endpoints. `level` selects the code length (such as `HS6`) and
  `commodity` the code itself, e.g. `090111` for green coffee.

NAICS
  The North American Industry Classification System, used by the
  `imports/naics` and `exports/naics` endpoints.

end-use
  The Census end-use commodity classification (e.g. `00000` for green coffee),
  used by the `imports/enduse` and `exports/enduse` endpoints.

customs value
  The value of imports as appraised by U.S. Customs (`GEN_VAL_MO`). It excludes
  freight and insurance, so it is close to the {term}`FOB` value.

import charges
  Freight and insurance to the first U.S. port (`GEN_CHA_MO`, and per mode of
  transport `VES_CHA_MO`, `CNT_CHA_MO`, `AIR_CHA_MO`).

FOB
  Free on board: the value of goods at the port of export, before international
  freight and insurance.

CIF
  Cost, insurance and freight: the {term}`customs value` plus the
  {term}`import charges` (`GEN_CIF_MO`), i.e. the delivered value.

aggregate
  A partner row that is a grouping or a total (such as the European Union)
  rather than a single country. `countries_only=True` and
  {py:func}`~census_trade.drop_aggregates` remove them.
```
