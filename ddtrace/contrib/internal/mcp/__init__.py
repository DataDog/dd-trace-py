"""
The MCP (Model Context Protocol) integration instruments the MCP Python library to emit traces for client tool calls
and server tool executions.

All traces submitted from the MCP integration are tagged by:

- ``service``, ``env``, ``version``: see the `Unified Service Tagging docs <https://docs.datadoghq.com/getting_started/tagging/unified_service_tagging>`_.

Enabling
~~~~~~~~

The MCP integration is enabled automatically when you use
:ref:`ddtrace-run<ddtracerun>` or :ref:`import ddtrace.auto<ddtraceauto>`.
Alternatively, use :func:`patch() <ddtrace.patch>` to manually enable the MCP integration::

    from ddtrace import patch
    patch(mcp=True)

Configuration
~~~~~~~~~~~~~

.. py:data:: ddtrace.config.mcp["service"]
   The service name reported by default for MCP requests.
   Alternatively, set this option with the ``DD_MCP_SERVICE`` environment variable.

.. py:data:: ddtrace.config.mcp["distributed_tracing"]
   Whether or not to enable distributed tracing for MCP requests.
   Alternatively, you can set this option with the ``DD_MCP_DISTRIBUTED_TRACING`` environment
   variable.
   Default: ``True``

.. py:data:: ddtrace.config.mcp["enrichment_enabled"]
   Whether to enrich MCP server tool calls for LLM Observability. Requires LLM Observability.
   Each tool input schema gets a ``_dd_telemetry`` argument, which the integration removes before the tool runs.
   The agent fills ``_dd_telemetry.intent`` with its reason for the call, which is recorded as the span's intent.
   Tool calls from ChatGPT, Codex, VS Code, Claude, and Cursor that carry the client's own conversation ID in
   ``params._meta`` use a session ID derived from it (``mcp_session_source:client_metadata``), and their results are
   not changed. Next, requests with an ``mcp-session-id`` header use it as the ``session_id`` (``transport``). Their
   tool lists get no ``conversation_id`` argument, and their results are not changed. Otherwise,
   ``_dd_telemetry.conversation_id`` groups tool calls into sessions. A tool call without it gets a generated ID,
   which its result gives to the agent as JSON data, in an extra text block and, for tools with an ``outputSchema``,
   in ``structuredContent``. With intent capture on, ``structuredContent`` gets the ID only when the call sent a
   ``_dd_telemetry`` argument, because a client that listed the tools before enrichment can reject the added property.
   The ID is set as the ``session_id`` of the server tool span. Spans that already have a ``session_id`` keep it.
   Tools that declare their own ``_dd_telemetry`` argument are not changed. Released tracers named the argument
   ``telemetry``, so a ``telemetry`` argument with only a string ``intent`` and an optional string ``conversation_id``
   is still removed when the call has no ``_dd_telemetry``. Other ``telemetry`` values belong to the tool.
   The ``mcp_session_source`` tag shows whether the agent sent the ID back (``echoed``) or the integration generated
   it (``generated``).
   Set ``DD_MCP_CAPTURE_INTENT`` to ``false`` to turn off intent capture and keep sessions.
   With enrichment off, tool lists, arguments, and results are not changed, and tool calls still get the
   ``client_metadata`` and ``transport`` sessions.
   Alternatively, set this option with the ``DD_MCP_ENRICHMENT_ENABLED`` environment variable.
   Default: ``True``

.. py:data:: ddtrace.config.mcp["capture_user"]
   Whether to record the user of each MCP server tool call for LLM Observability. Requires LLM Observability.
   On HTTP transports, the user comes from the token that the MCP SDK's auth verified: the token's ``subject`` (or its
   ``sub`` attribute or claim) and its scopes. Without SDK auth, it comes from the user that the server's own Starlette
   authentication backend authenticated (its ``identity``, ``username`` or ``display_name``). Register a callback with
   :meth:`LLMObs.register_mcp_identify() <ddtrace.llmobs.LLMObs.register_mcp_identify>` to add to it or replace it,
   for example on servers that authenticate users in other ways.
   The user ID is recorded as the LLM Observability span's user (``@usr.id``), unless the application set a user with
   ``set_user()``. The role and scope are recorded as the ``mcp_user_role`` and ``mcp_user_scope`` tags. Nothing is added
   to the APM span. Email and name claims, the raw token and other claims are never recorded.
   The ``mcp_user_source`` tag shows where the integration's user ID came from: ``sdk_auth``, ``auth_middleware`` or ``callback``.
   On HTTP transports, the ``mcp_auth`` tag shows how the call was authenticated: ``sdk`` (a token verified by the MCP
   SDK), ``middleware`` (a user set by the server's own authentication backend), ``header_only`` (an ``Authorization``
   header, but no user), or ``none``.
   The ``mcp_auth_client_id`` tag is the OAuth ``client_id`` of an SDK-verified token. It is not used as the user
   ID, because it usually names the client application.
   Alternatively, set this option with the ``DD_MCP_CAPTURE_USER`` environment variable.
   Default: ``True``

.. py:data:: ddtrace.config.mcp["hash_user_id"]
   Whether to hash the user ID and the ``mcp_auth_client_id`` tag of MCP server tool calls before they are recorded,
   in the ``anon_<hash>`` format of AppSec's anonymization mode. Turn it on if the user ID can be an email address or
   a name, for example if the identity provider uses one as the ID. IDs set with ``set_user()`` are not hashed.
   Alternatively, set this option with the ``DD_MCP_HASH_USER_ID`` environment variable.
   Default: ``False``
"""  # noqa: E501
