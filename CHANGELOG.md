# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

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

[Unreleased]: https://github.com/hmorao95/census-trade-api/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/hmorao95/census-trade-api/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/hmorao95/census-trade-api/releases/tag/v0.1.0
