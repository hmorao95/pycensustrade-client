"""This module lists the supported Census trade endpoints and the predicate each one filters on."""

from __future__ import annotations  # For postponed evaluation of annotations

# The supported endpoints: the predicate that holds the classification code, and
# a one-line description. The commodity convenience argument of get_data maps to
# that predicate.
_ENDPOINTS: dict[str, tuple[str, str]] = {
    "imports/hs": ("I_COMMODITY", "Imports by Harmonized System code"),
    "exports/hs": ("E_COMMODITY", "Exports by Harmonized System (Schedule B) code"),
    "imports/naics": ("NAICS", "Imports by NAICS code"),
    "exports/naics": ("NAICS", "Exports by NAICS code"),
    "imports/enduse": ("I_ENDUSE", "Imports by end-use code"),
    "exports/enduse": ("E_ENDUSE", "Exports by end-use code"),
}
