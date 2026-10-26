"""
Module entry point enabling ``python -m census_trade``.

Running the package as a module delegates to :func:`census_trade.core.main`,
which launches the Fire-generated command-line interface, like the
``census-trade`` console script.
"""

from __future__ import annotations

from census_trade.core import main

if __name__ == "__main__":
    main()
