import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Optional

from flask import Blueprint
from flask import Flask
from flask import Response
from flask import request

# from ddtrace.appsec.iast import ddtrace_iast_flask_patch
from ddtrace import config
from ddtrace.constants import USER_KEEP
from ddtrace.constants import USER_REJECT
from ddtrace.trace import tracer
from tests.appsec.contrib_appsec.encoded_response import encode_json_body
from tests.webclient import PingFilter


tracer.configure(trace_processors=[PingFilter()])
DOWNSTREAM_HTTP_TIMEOUT = 2.0
cur_dir = os.path.dirname(os.path.realpath(__file__))
tmpl_path = os.path.join(cur_dir, "test_templates")
app = Flask(__name__, template_folder=tmpl_path)


@app.route("/", methods=["GET", "POST", "OPTIONS"])
def index():
    return "ok ASM"


asm = Blueprint("asm", __name__, url_prefix="/asm")


@asm.route("/", methods=["GET", "POST", "OPTIONS"])
@asm.route("/<int:param_int>/<string:param_str>/", methods=["GET", "POST", "OPTIONS"])
@asm.route("/<int:param_int>/<string:param_str>", methods=["GET", "POST", "OPTIONS"])
def multi_view(param_int=0, param_str=""):
    query_params = request.args.to_dict()
    body = {
        "path_params": {"param_int": param_int, "param_str": param_str},
        "query_params": query_params,
        "cookies": dict(request.cookies),
        "body": request.data.decode("utf-8"),
        "method": request.method,
    }
    status = int(query_params.get("status", "200"))
    headers_query = query_params.get("headers", "").split(",")
    priority = query_params.get("priority", None)
    if priority in ("keep", "drop"):
        span = tracer.current_span()
        if span is not None:
            span._override_sampling_decision(USER_KEEP if priority == "keep" else USER_REJECT)
    response_headers = {}
    for header in headers_query:
        vk = header.split("=")
        if len(vk) == 2:
            response_headers[vk[0]] = vk[1]
    coding = query_params.get("compress")
    if coding:
        response_headers["Content-Encoding"] = coding
        return Response(encode_json_body(body, coding), status, response_headers, mimetype="application/json")
    return body, status, response_headers


@app.route("/new_service/<string:service_name>/", methods=["GET", "POST", "OPTIONS"])
@app.route("/new_service/<string:service_name>", methods=["GET", "POST", "OPTIONS"])
def new_service(service_name: str):
    config.flask.service = service_name
    with tracer.start_span("span_with_new_service", service=service_name):
        # Generate a root span with the new service name. On span finish,
        # the service name will be added to the extra services queue.
        pass
    return service_name


DB = sqlite3.connect(":memory:")
DB.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT)")
DB.execute("INSERT INTO users (id, name) VALUES ('1_secret_id', 'Alice')")
DB.execute("INSERT INTO users (id, name) VALUES ('2_secret_id', 'Bob')")
DB.execute("INSERT INTO users (id, name) VALUES ('3_secret_id', 'Christophe')")


@app.route("/rasp/<string:endpoint>/", methods=["GET", "POST", "OPTIONS"])
def rasp(endpoint: str):
    query_params = request.args
    if endpoint == "lfi":
        res = ["lfi endpoint"]
        for param in query_params:
            if param.startswith("filename"):
                filename = query_params[param]
                try:
                    if param.startswith("filename_pathlib"):
                        with Path(filename).open("rb") as f:
                            res.append(f"File (pathlib): {f.read()}")
                    else:
                        with open(filename, "rb") as f:
                            res.append(f"File: {f.read()}")
                except Exception as e:
                    res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return "<\\br>\n".join(res)
    elif endpoint == "ssrf":
        res = ["ssrf endpoint"]
        for param in query_params:
            if param.startswith("url"):
                urlname = query_params[param]
                if not urlname.startswith("http"):
                    urlname = f"http://{urlname}"
            try:
                if param.startswith("url_urlopen_request"):
                    import urllib.request

                    req = urllib.request.Request(urlname)
                    with urllib.request.urlopen(req, timeout=0.15) as f:
                        res.append(f"Url: {f.read()}")
                elif param.startswith("url_urlopen_string"):
                    import urllib.request

                    with urllib.request.urlopen(urlname, timeout=0.15) as f:
                        res.append(f"Url: {f.read()}")
                elif param.startswith("url_requests"):
                    import requests

                    r = requests.get(urlname, timeout=0.15)
                    res.append(f"Url: {r.text}")
                elif param.startswith("url_httpx2_async"):
                    import asyncio

                    import httpx2

                    async def _request():
                        async with httpx2.AsyncClient() as client:
                            return await client.get(urlname, timeout=0.15)

                    r = asyncio.run(_request())
                    res.append(f"Url: {r.text}")
                elif param.startswith("url_httpx2"):
                    import httpx2

                    r = httpx2.get(urlname, timeout=0.15)
                    res.append(f"Url: {r.text}")
                elif param.startswith("url_httpx_async"):
                    import asyncio

                    import httpx

                    async def _request():
                        async with httpx.AsyncClient() as client:
                            return await client.get(urlname, timeout=0.15)

                    r = asyncio.run(_request())
                    res.append(f"Url: {r.text}")
                elif param.startswith("url_httpx"):
                    import httpx

                    r = httpx.get(urlname, timeout=0.15)
                    res.append(f"Url: {r.text}")
            except Exception as e:
                res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return "<\\br>\n".join(res)
    elif endpoint == "sql_injection":
        res = ["sql_injection endpoint"]
        for param in query_params:
            if param.startswith("user_id"):
                user_id = query_params[param]
            try:
                if param.startswith("user_id"):
                    cursor = DB.execute(f"SELECT * FROM users WHERE id = {user_id}")
                    res.append(f"Url: {list(cursor)}")
            except Exception as e:
                res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return "<\\br>\n".join(res)
    elif endpoint == "shell_injection":
        res = ["shell_injection endpoint"]
        for param in query_params:
            if param.startswith("cmd"):
                cmd = query_params[param]
                try:
                    if param.startswith("cmdsys"):
                        res.append(f"cmd stdout: {os.system(f'ls {cmd}')}")
                    else:
                        res.append(f"cmd stdout: {subprocess.run(f'ls {cmd}', shell=True)}")
                except Exception as e:
                    res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return "<\\br>\n".join(res)
    elif endpoint == "command_injection":
        res = ["command_injection endpoint"]
        for param in query_params:
            if param.startswith("cmda"):
                cmd = query_params[param]
                try:
                    res.append(f"cmd stdout: {subprocess.run((cmd, '-c', '3', 'localhost'))}")
                except Exception as e:
                    res.append(f"Error: {e}")
            elif param.startswith("cmds"):
                cmd = query_params[param]
                try:
                    res.append(f"cmd stdout: {subprocess.run(cmd)}")
                except Exception as e:
                    res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return "<\\br>\n".join(res)
    tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
    return f"Unknown endpoint: {endpoint}"


@app.route("/multi-param/<first>.<last>/", methods=["GET"])
def multi_param_segment(first: str, last: str):
    return {"first": first, "last": last}


@app.route("/files/<path:file_path>", methods=["GET"])
def files_catch_all(file_path: str):
    return {"file_path": file_path}


@app.route("/redirect/<string:route>/<int:port>", methods=["GET", "POST"])
def redirect(route: str, port: int):
    import urllib.request

    url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.data.decode()
    if body_str:
        body = json.loads(body_str)
    else:
        body = None
    try:
        if body:
            request_urllib = urllib.request.Request(
                url,
                method="POST",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "TagRoute": route},
            )
        else:
            request_urllib = urllib.request.Request(url, method="GET", headers={"TagRoute": route})
        with urllib.request.urlopen(request_urllib, timeout=DOWNSTREAM_HTTP_TIMEOUT) as f:
            payload = {"payload": f.read().decode(errors="ignore")}
    except Exception as e:
        import traceback

        payload = {"error": repr(e), "trace": traceback.format_exc()}
    return payload


@app.route("/redirect_requests/<string:route>/<int:port>", methods=["GET", "POST"])
def redirect_requests(route: str, port: int):
    import requests

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.data.decode()
    if body_str:
        body = body_str
    else:
        body = None
    method = "POST" if body is not None else "GET"
    headers = {"TagRoute": route}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with requests.Session() as s:
            response = s.request(method, full_url, data=body, headers=headers)
            payload = {"payload": response.text}
    except Exception as e:
        import traceback

        payload = {"error": repr(e), "trace": traceback.format_exc()}
    return payload


@app.route("/redirect_httpx2/<string:route>/<int:port>", methods=["GET", "POST"])
@app.route("/redirect_httpx/<string:route>/<int:port>", methods=["GET", "POST"])
def redirect_httpx(route: str, port: int):
    if f"{request.script_root}{request.path}".startswith("/redirect_httpx2/"):
        import httpx2 as httpx_client
    else:
        import httpx as httpx_client

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.data.decode()
    if body_str:
        body = body_str
    else:
        body = None
    method = "POST" if body is not None else "GET"
    headers = {"TagRoute": route}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with httpx_client.Client() as client:
            response = client.request(
                method,
                full_url,
                content=body,
                headers=headers,
                timeout=DOWNSTREAM_HTTP_TIMEOUT,
                follow_redirects=True,
            )
            payload = {"payload": response.text}
    except Exception as e:
        import traceback

        payload = {"error": repr(e), "trace": traceback.format_exc()}
    return payload


@app.route("/redirect_httpx2_async/<string:route>/<int:port>", methods=["GET", "POST"])
@app.route("/redirect_httpx_async/<string:route>/<int:port>", methods=["GET", "POST"])
def redirect_httpx_async(route: str, port: int):
    import asyncio

    if f"{request.script_root}{request.path}".startswith("/redirect_httpx2_async/"):
        import httpx2 as httpx_client
    else:
        import httpx as httpx_client

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.data.decode()
    if body_str:
        body = body_str
    else:
        body = None
    method = "POST" if body is not None else "GET"
    headers = {"TagRoute": route}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:

        async def _request():
            async with httpx_client.AsyncClient() as client:
                return await client.request(
                    method,
                    full_url,
                    content=body,
                    headers=headers,
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                    follow_redirects=True,
                )

        response = asyncio.run(_request())
        payload = {"payload": response.text}
    except Exception as e:
        import traceback

        payload = {"error": repr(e), "trace": traceback.format_exc()}
    return payload


@app.route("/redirect_urllib3/<string:route>/<int:port>", methods=["GET", "POST"])
def redirect_urllib3(route: str, port: int):
    import urllib3

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.data.decode()
    body = body_str if body_str else None
    method = "POST" if body is not None else "GET"
    headers = {"TagRoute": route}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        http = urllib3.PoolManager()
        response = http.request(
            method,
            full_url,
            body=body.encode() if body is not None else None,
            headers=headers,
            timeout=DOWNSTREAM_HTTP_TIMEOUT,
        )
        payload = {"payload": response.data.decode(errors="ignore")}
    except Exception as e:
        import traceback

        payload = {"error": repr(e), "trace": traceback.format_exc()}
    return payload


# Auto user event manual instrumentation


@app.route("/login/", methods=["GET"])
@app.route("/login", methods=["GET"])
def login_user():
    """manual instrumentation login endpoint"""
    from ddtrace.appsec import trace_utils as appsec_trace_utils

    USERS = {
        "test": {"email": "testuser@ddog.com", "password": "1234", "name": "test", "id": "social-security-id"},
        "testuuid": {
            "email": "testuseruuid@ddog.com",
            "password": "1234",
            "name": "testuuid",
            "id": "591dc126-8431-4d0f-9509-b23318d3dce4",
        },
    }

    def authenticate(username: str, password: str) -> Optional[str]:
        """authenticate user"""
        if username in USERS:
            if USERS[username]["password"] == password:
                return USERS[username]["id"]
            else:
                appsec_trace_utils.track_user_login_failure_event(
                    tracer, user_id=USERS[username]["id"], exists=True, login_events_mode="auto", login=username
                )
                return None
        appsec_trace_utils.track_user_login_failure_event(
            tracer, user_id=username, exists=False, login_events_mode="auto", login=username
        )
        return None

    def login(user_id: str, login: str) -> None:
        """login user"""
        appsec_trace_utils.track_user_login_success_event(
            tracer, user_id=user_id, login_events_mode="auto", login=login
        )

    username = request.args.get("username", "")
    password = request.args.get("password", "")
    user_id = authenticate(username=username, password=password)
    if user_id is not None:
        login(user_id, username)
        return "OK"
    return "login failure", 401


@app.route("/login_sdk/", methods=["GET"])
@app.route("/login_sdk", methods=["GET"])
def login_user_sdk():
    """manual instrumentation login endpoint using SDK V2"""
    try:
        from ddtrace.appsec import track_user_sdk
    except ImportError:
        return "SDK V2 not available", 422

    USERS = {
        "test": {"email": "testuser@ddog.com", "password": "1234", "name": "test", "id": "social-security-id"},
        "testuuid": {
            "email": "testuseruuid@ddog.com",
            "password": "1234",
            "name": "testuuid",
            "id": "591dc126-8431-4d0f-9509-b23318d3dce4",
        },
    }
    metadata = json.loads(request.args.get("metadata", "{}"))

    def authenticate(username: str, password: str) -> Optional[str]:
        """authenticate user"""
        if username in USERS:
            if USERS[username]["password"] == password:
                return USERS[username]["id"]
            track_user_sdk.track_login_failure(
                login=username, user_id=USERS[username]["id"], exists=True, metadata=metadata
            )
            return None
        track_user_sdk.track_login_failure(login=username, exists=False, metadata=metadata)
        return None

    def login(user_id: str, login: str) -> None:
        """login user"""
        track_user_sdk.track_login_success(login=login, user_id=user_id, metadata=metadata)

    username = request.args.get("username", "")
    password = request.args.get("password", "")
    user_id = authenticate(username=username, password=password)
    if user_id is not None:
        login(user_id, username)
        return "OK"
    return "login failure", 401


@app.route("/block_request/", methods=["GET"])
def block_request():
    from ddtrace.appsec.trace_utils import block_request as appsec_block_request

    appsec_block_request()
    return "not blocked"


@app.route("/exception-group-block", methods=["GET"])
def exception_group_block():
    """Endpoint to test that BlockingException wrapped in BaseExceptionGroup is properly handled."""
    if sys.version_info < (3, 11) or request.args.get("block") != "true":
        return "ok", 200

    from ddtrace.appsec._utils import Block_config
    from ddtrace.internal._exceptions import BlockingException

    raise BaseExceptionGroup("test", [BlockingException(Block_config())])  # noqa: F821


@app.route("/buggy_endpoint/", methods=None)
def buggy_endpoint():
    return ""


@app.before_request
def service_renaming():
    if request.headers.get("x-rename-service", "false") == "true":
        service_name = "sub-service"
        root_span = tracer.current_root_span()
        if root_span is not None:
            root_span.service = service_name
            root_span.set_tag("scope", service_name)


app.register_blueprint(asm)
