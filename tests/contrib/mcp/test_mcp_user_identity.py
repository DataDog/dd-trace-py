import asyncio
import json
from types import SimpleNamespace

import pytest

from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._contrib._subscribers import get_integration
from ddtrace.llmobs._mcp_identity import hash_user_value
from ddtrace.llmobs._utils import _get_llmobs_data_metastruct
from ddtrace.llmobs._utils import get_llmobs_tags
from tests.contrib.mcp.conftest import MCP_V2
from tests.utils import override_config


RAW_TOKEN = "raw-bearer-token"


@pytest.fixture(autouse=True)
def reset_identify():
    yield
    LLMObs.register_mcp_identify(None)


def _token(**fields):
    return SimpleNamespace(token=RAW_TOKEN, client_id="claude-code", scopes=["read", "write"], **fields)


CLIENT_ID_HASH = hash_user_value("claude-code")


def _http_request(token=None, authorization=None, user=None):
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

    scope = {"user": AuthenticatedUser(token) if token is not None else user} if token or user else {}
    headers = {"authorization": authorization} if authorization else {}
    return SimpleNamespace(scope=scope, headers=headers)


def _llmobs_user_id(span):
    return ((_get_llmobs_data_metastruct(span) or {}).get("usr") or {}).get("id")


def _user_tags(http_request):
    """The span's LLMObs user ID (as "usr.id") and mcp_* LLMObs tags."""
    with LLMObs.tool(name="calculator") as span:
        get_integration("mcp").set_user_tags(span, http_request)
    # The user is recorded for LLMObs only
    assert not [k for k in span.get_tags() if k.startswith("usr.")]
    tags = {k: v for k, v in get_llmobs_tags(span).items() if k.startswith("mcp_")}
    user_id = _llmobs_user_id(span)
    if user_id:
        tags["usr.id"] = user_id
        assert get_llmobs_tags(span)["subject_identifier"] == user_id
    return tags, span


def test_sdk_auth_user_is_hashed(mcp_llmobs):
    token = _token(subject="alice-sub", claims={"email": "alice@example.com", "name": "Alice", "org": "acme"})
    tags, span = _user_tags(_http_request(token, authorization="Bearer " + RAW_TOKEN))

    assert tags == {
        "usr.id": hash_user_value("alice-sub"),
        "mcp_user_scope": "read write",
        "mcp_auth": "sdk",
        "mcp_auth_client_id": CLIENT_ID_HASH,
        "mcp_user_source": "sdk_auth",
    }
    recorded = json.dumps([_get_llmobs_data_metastruct(span), span.get_tags()], default=str)
    for raw in (RAW_TOKEN, "alice-sub", "alice@example.com", "Alice", "acme", "claude-code"):
        assert raw not in recorded


@pytest.mark.parametrize("fields", [{"claims": {"sub": "bob-sub"}}, {"sub": "bob-sub"}])
def test_sub_used_without_subject(mcp_llmobs, fields):
    tags, _ = _user_tags(_http_request(_token(**fields)))

    assert tags["usr.id"] == hash_user_value("bob-sub")


def test_client_id_is_not_a_user(mcp_llmobs):
    tags, _ = _user_tags(_http_request(_token()))

    assert tags == {"mcp_user_scope": "read write", "mcp_auth": "sdk", "mcp_auth_client_id": CLIENT_ID_HASH}


@pytest.mark.parametrize(
    "http_request, expected",
    [
        (_http_request(authorization="Bearer abc"), {"mcp_auth": "header_only"}),
        (_http_request(), {"mcp_auth": "none"}),
        (None, {}),
    ],
)
def test_auth_tag_without_sdk_auth(mcp_llmobs, http_request, expected):
    tags, _ = _user_tags(http_request)

    assert tags == expected


def test_identify_callback_replaces_fields(mcp_llmobs):
    requests = []

    def identify(request):
        requests.append(request)
        return {"id": "user-1", "role": "admin", "scope": ""}

    LLMObs.register_mcp_identify(identify)
    token = _token(subject="alice-sub", claims={"email": "alice@example.com"})
    tags, _ = _user_tags(_http_request(token, authorization="Bearer x"))

    assert tags == {
        "usr.id": hash_user_value("user-1"),
        "mcp_user_role": "admin",
        "mcp_user_scope": "read write",
        "mcp_auth": "sdk",
        "mcp_auth_client_id": CLIENT_ID_HASH,
        "mcp_user_source": "callback",
    }
    assert requests[0].access_token is token
    assert requests[0].headers == {"authorization": "Bearer x"}


def test_auth_middleware_user(mcp_llmobs):
    from starlette.authentication import SimpleUser

    tags, _ = _user_tags(_http_request(user=SimpleUser("bob"), authorization="Bearer x"))

    assert tags == {"usr.id": hash_user_value("bob"), "mcp_auth": "middleware", "mcp_user_source": "auth_middleware"}


def test_access_token_needs_sdk_auth(mcp_llmobs):
    from starlette.authentication import SimpleUser

    # A server's own user class that also holds a token: its user is a middleware user, and the token is not used
    user = SimpleUser("bob")
    user.access_token = _token(subject="not-the-user")
    tags, _ = _user_tags(_http_request(user=user, authorization="Bearer x"))

    assert tags == {"usr.id": hash_user_value("bob"), "mcp_auth": "middleware", "mcp_user_source": "auth_middleware"}


def test_identifiers_are_hashed_as_they_are(mcp_llmobs):
    tags, _ = _user_tags(_http_request(_token(subject="alice-sub ")))

    assert tags["usr.id"] == hash_user_value("alice-sub ") != hash_user_value("alice-sub")


def test_identify_request_repr_has_no_credentials():
    from ddtrace.llmobs.types import MCPIdentifyRequest

    request = MCPIdentifyRequest(_token(), {"authorization": "Bearer " + RAW_TOKEN})

    assert RAW_TOKEN not in repr(request)


def test_unauthenticated_middleware_user_is_not_a_user(mcp_llmobs):
    from starlette.authentication import UnauthenticatedUser

    tags, _ = _user_tags(_http_request(user=UnauthenticatedUser(), authorization="Bearer x"))

    assert tags == {"mcp_auth": "header_only"}


@pytest.mark.parametrize("result", [None, "not-a-dict", {"id": "  "}])
def test_identify_callback_without_user_keeps_sdk_auth_user(mcp_llmobs, result):
    LLMObs.register_mcp_identify(lambda request: result)
    tags, _ = _user_tags(_http_request(_token(subject="alice-sub")))

    assert (tags["usr.id"], tags["mcp_user_source"]) == (hash_user_value("alice-sub"), "sdk_auth")


def test_identify_callback_error_keeps_sdk_auth_user(mcp_llmobs):
    def identify(request):
        raise RuntimeError("lookup failed for " + RAW_TOKEN)

    LLMObs.register_mcp_identify(identify)
    tags, _ = _user_tags(_http_request(_token(subject="alice-sub")))

    assert tags["usr.id"] == hash_user_value("alice-sub")


@pytest.mark.parametrize("root_user", [None, "app-user"])
def test_user_is_set_on_the_tool_span_only(mcp_llmobs, root_user):
    with LLMObs.workflow(name="http.request") as root:
        if root_user:
            root.set_tag("usr.id", root_user)
        with LLMObs.tool(name="calculator") as span:
            get_integration("mcp").set_user_tags(span, _http_request(_token(subject="alice-sub")))

    assert root.get_tag("usr.id") == root_user
    assert _llmobs_user_id(span) == hash_user_value("alice-sub")


def test_hashing_off(mcp_llmobs):
    with override_config("mcp", dict(hash_user_id=False)):
        tags, _ = _user_tags(_http_request(_token(subject="alice-sub")))

    assert (tags["usr.id"], tags["mcp_auth_client_id"]) == ("alice-sub", "claude-code")


def test_long_plain_values_are_cut(mcp_llmobs):
    LLMObs.register_mcp_identify(lambda request: {"id": "u" * 1000, "role": "r" * 1000})
    tags, _ = _user_tags(None)

    assert tags["usr.id"] == hash_user_value("u" * 1000)
    assert tags["mcp_user_role"] == "r" * 256


def _call_tool_in_memory():
    if MCP_V2:
        from mcp import Client
        from mcp.server.mcpserver import MCPServer

        server = MCPServer(name="TestServer")
    else:
        from mcp.server.fastmcp import FastMCP
        from mcp.shared.memory import create_connected_server_and_client_session

        server = FastMCP(name="TestServer")

    @server.tool()
    def calculator(a: int, b: int) -> int:
        return a + b

    async def run():
        if MCP_V2:
            async with Client(server) as client:
                await client.call_tool("calculator", {"a": 1, "b": 2})
        else:
            async with create_connected_server_and_client_session(server._mcp_server) as client:
                await client.call_tool("calculator", {"a": 1, "b": 2})

    asyncio.run(run())


def _server_span_tags(test_spans):
    spans = [span for trace in test_spans.pop_traces() for span in trace]
    span = next(span for span in spans if span.resource == "server_tool_call")
    user_id = _llmobs_user_id(span)
    return {**get_llmobs_tags(span), **({"usr.id": user_id} if user_id else {})}


def test_identify_callback_runs_on_tool_calls(mcp_llmobs, test_spans):
    requests = []

    def identify(request):
        requests.append(request)
        return {"id": "user-1"}

    LLMObs.register_mcp_identify(identify)
    _call_tool_in_memory()

    tags = _server_span_tags(test_spans)
    assert len(requests) == 1
    assert (tags["usr.id"], tags["mcp_user_source"]) == (hash_user_value("user-1"), "callback")
    # In-memory transports have no HTTP request, so there is no auth to report
    assert "mcp_auth" not in tags


def test_capture_user_disabled(mcp_llmobs, test_spans):
    LLMObs.register_mcp_identify(lambda request: {"id": "user-1"})
    with override_config("mcp", dict(capture_user=False)):
        _call_tool_in_memory()

    assert "usr.id" not in _server_span_tags(test_spans)


def _free_port():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("stateless", [True, False])
def test_sdk_auth_user_over_http(mcp_llmobs, test_spans, stateless):
    import threading
    import time

    from mcp.client.session import ClientSession
    from mcp.server.auth.provider import AccessToken
    from mcp.server.auth.settings import AuthSettings
    from pydantic import AnyHttpUrl
    import uvicorn

    if "subject" not in AccessToken.model_fields:
        pytest.skip("mcp<1.27.2 tokens have no subject")
    users = {"tok-alice": "alice-sub", "tok-bob": "bob-sub"}
    port = _free_port()

    class Verifier:
        async def verify_token(self, token):
            if token in users:
                return AccessToken(token=token, client_id="test-client", scopes=["read"], subject=users[token])
            return None

    auth = AuthSettings(
        issuer_url=AnyHttpUrl("https://auth.example.com"),
        resource_server_url=AnyHttpUrl(f"http://127.0.0.1:{port}"),
        required_scopes=["read"],
    )
    if MCP_V2:
        from mcp.server.mcpserver import MCPServer

        server = MCPServer(name="TestServer", token_verifier=Verifier(), auth=auth)
        app = server.streamable_http_app(stateless_http=stateless)
    else:
        from mcp.server.fastmcp import FastMCP

        server = FastMCP(name="TestServer", token_verifier=Verifier(), auth=auth, stateless_http=stateless)
        app = server.streamable_http_app()

    @server.tool()
    def calculator(a: int, b: int) -> int:
        return a + b

    uvicorn_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uvicorn_server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the test MCP server did not start"
        time.sleep(0.01)

    async def call(token):
        url = f"http://127.0.0.1:{port}/mcp"
        headers = {"Authorization": f"Bearer {token}"}
        if MCP_V2:
            import httpx2
            from mcp.client.streamable_http import streamable_http_client

            transport = streamable_http_client(url, http_client=httpx2.AsyncClient(headers=headers))
        else:
            from mcp.client.streamable_http import streamablehttp_client

            transport = streamablehttp_client(url, headers=headers)
        async with transport as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                await session.call_tool("calculator", {"a": 1, "b": 2})

    async def run():
        await asyncio.gather(call("tok-alice"), call("tok-bob"))

    try:
        asyncio.run(run())
    finally:
        uvicorn_server.should_exit = True
        thread.join(timeout=5)

    spans = [span for trace in test_spans.pop_traces() for span in trace if span.resource == "server_tool_call"]
    assert sorted(_llmobs_user_id(span) for span in spans) == sorted(hash_user_value(user) for user in users.values())
    assert {get_llmobs_tags(span)["mcp_auth"] for span in spans} == {"sdk"}
    assert not [k for span in spans for k in span.get_tags() if k.startswith("usr.")]
