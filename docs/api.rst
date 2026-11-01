API reference
=============

Clients
-------

.. autoclass:: census_trade.CensusTrade
   :members:
   :inherited-members:
   :undoc-members:
   :show-inheritance:

.. autoclass:: census_trade.AsyncCensusTrade
   :members:
   :inherited-members:
   :undoc-members:
   :show-inheritance:

Helpers
-------

.. autofunction:: census_trade.add_freight_metrics

.. autofunction:: census_trade.drop_aggregates

Constants
---------

.. data:: census_trade.DEFAULT_CACHE_DIR

   Default value of every client's ``cache_dir`` argument: cache raw API
   responses in ``~/.cache/census_trade``. The home directory is looked up when
   the client is built, not when the package is imported. Pass
   ``cache_dir=None`` (or ``""``) to disable the on-disk cache, or a path to use
   that directory.

Command line
------------

.. autofunction:: census_trade.main
