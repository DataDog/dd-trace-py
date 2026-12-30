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
"""  # noqa: E501
