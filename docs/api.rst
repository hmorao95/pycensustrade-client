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
      force_user_agent, announce_each_attempt, default_connect_timeout,
      rate_limits, session_headers, adapter_retry_args, retry_methods,
      adapter_raise_on_status, retry_class, refused_statuses,
      throttle_redirects, caller_session, key_repr_name, chain_transport_cause,
      session_user_agent, live_retry_policy, give_up_on_last,
      announce_retry_kinds

.. autoclass:: census_trade.AsyncCensusTrade
   :members:
   :inherited-members:
   :undoc-members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_header, key_required,
      missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent, announce_each_attempt, default_connect_timeout,
      rate_limits, session_headers, adapter_retry_args, retry_methods,
      adapter_raise_on_status, retry_class, refused_statuses,
      throttle_redirects, caller_session, key_repr_name, chain_transport_cause,
      session_user_agent, live_retry_policy, give_up_on_last,
      announce_retry_kinds

Helpers
-------

.. autofunction:: census_trade.add_freight_metrics

.. autofunction:: census_trade.drop_aggregates

Command line
------------

.. autofunction:: census_trade.cli.cli

``census_trade.main`` is the same function under its earlier name.
