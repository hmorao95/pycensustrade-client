API reference
=============

Clients
-------

.. autoclass:: census_trade.CensusTrade
   :members:
   :inherited-members:
   :undoc-members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_header, key_required,
      missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent

.. autoclass:: census_trade.AsyncCensusTrade
   :members:
   :inherited-members:
   :undoc-members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_header, key_required,
      missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent

Helpers
-------

.. autofunction:: census_trade.add_freight_metrics

.. autofunction:: census_trade.drop_aggregates

Command line
------------

.. autofunction:: census_trade.cli.cli

``census_trade.main`` is the same function under its earlier name.
