import asyncio
from collections.abc import AsyncGenerator
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Optional

from fastapi import Depends
from fastapi import FastAPI
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from ddtrace import config
import ddtrace.constants
from ddtrace.trace import tracer
from tests.appsec.contrib_appsec.encoded_response import encode_json_body


fake_secret_token = "DataDog"
DOWNSTREAM_HTTP_TIMEOUT = 2.0

fake_db = {
    "foo": {"id": "foo", "name": "Foo", "description": "This item's description is foo."},
    "bar": {"id": "bar", "name": "Bar", "description": "The bartenders"},
    "testUserID": {"userid": "testUserID", "name": "Test User"},
}


class Item(BaseModel):
    id: str
    name: str
    description: Optional[str] = None


class User(BaseModel):
    userid: int
    name: str


def get_app():
    app = FastAPI()

    async def get_db() -> AsyncGenerator[sqlite3.Connection, None]:
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT)")
        db.execute("INSERT INTO users (id, name) VALUES ('1_secret_id', 'Alice')")
        db.execute("INSERT INTO users (id, name) VALUES ('2_secret_id', 'Bob')")
        db.execute("INSERT INTO users (id, name) VALUES ('3_secret_id', 'Christophe')")
        try:
            yield db
        finally:
            db.close()

    @app.middleware("http")
    async def passthrough_middleware(request: Request, call_next):
        """Middleware to test BlockingException nesting in ExceptionGroups (or BaseExceptionGroups)

        With middlewares, the BlockingException can become nested multiple levels deep inside
        an ExceptionGroup (or BaseExceptionGroup). The nesting depends the version of FastAPI
        and AnyIO used, as well as the version of python.
        By adding this empty middleware, we ensure that the BlockingException is caught
        no matter how deep the ExceptionGroup is nested or else the contrib tests fail.
        """
        return await call_next(request)

    @app.middleware("http")
    async def rename_service(request: Request, call_next):
        if request.headers.get("x-rename-service", "false").lower() == "true":
            service_name = "sub-service"
            root_span = tracer.current_root_span()
            if root_span is not None:
                root_span.service = service_name
                root_span.set_tag("scope", service_name)

        return await call_next(request)

    @app.get("/", response_class=HTMLResponse, status_code=200)
    @app.post("/", response_class=HTMLResponse, status_code=200)
    @app.options("/", response_class=HTMLResponse, status_code=200)
    async def read_homepage():  # noqa: B008
        return "ok ASM"

    @app.get("/asm/{param_int:int}/{param_str:str}/", response_class=JSONResponse)
    @app.post("/asm/{param_int:int}/{param_str:str}/", response_class=JSONResponse)
    @app.get("/asm/{param_int:int}/{param_str:str}", response_class=JSONResponse)
    @app.post("/asm/{param_int:int}/{param_str:str}", response_class=JSONResponse)
    async def multi_view(param_int: int, param_str: str, request: Request):  # noqa: B008
        query_params = dict(request.query_params)
        body = {
            "path_params": {"param_int": param_int, "param_str": param_str},
            "query_params": query_params,
            "cookies": dict(request.cookies),
            "body": (await request.body()).decode("utf-8"),
            "method": request.method,
        }
        status = int(query_params.get("status", "200"))
        headers_query = query_params.get("headers", "").split(",")
        priority = query_params.get("priority", None)
        if priority in ("keep", "drop"):
            tracer.current_span().set_tag(
                ddtrace.constants.MANUAL_KEEP_KEY if priority == "keep" else ddtrace.constants.MANUAL_DROP_KEY
            )
        response_headers = {}
        for header in headers_query:
            vk = header.split("=")
            if len(vk) == 2:
                response_headers[vk[0]] = vk[1]
        return JSONResponse(body, status_code=status, headers=response_headers)

    @app.get("/asm/")
    @app.post("/asm/")
    async def multi_view_no_param(request: Request):  # noqa: B008
        query_params = dict(request.query_params)
        body = {
            "path_params": {"param_int": 0, "param_str": ""},
            "query_params": query_params,
            "headers": dict(request.headers),
            "cookies": dict(request.cookies),
            "body": (await request.body()).decode("utf-8"),
            "method": request.method,
        }
        status = int(query_params.get("status", "200"))
        headers_query = query_params.get("headers", "").split(",")
        priority = query_params.get("priority", None)
        if priority in ("keep", "drop"):
            tracer.current_span().set_tag(
                ddtrace.constants.MANUAL_KEEP_KEY if priority == "keep" else ddtrace.constants.MANUAL_DROP_KEY
            )
        response_headers = {}
        for header in headers_query:
            vk = header.split("=")
            if len(vk) == 2:
                response_headers[vk[0]] = vk[1]
        coding = query_params.get("compress")
        if coding:
            response_headers["Content-Encoding"] = coding
            return Response(
                encode_json_body(body, coding),
                status_code=status,
                headers=response_headers,
                media_type="application/json",
            )
        return JSONResponse(body, status_code=status, headers=response_headers)

    @app.get("/multi-param/{first}.{last}/", response_class=JSONResponse)
    async def multi_param_segment(first: str, last: str):  # noqa: B008
        return {"first": first, "last": last}

    @app.get("/files/{file_path:path}", response_class=JSONResponse)
    async def files_catch_all(file_path: str):  # noqa: B008
        return {"file_path": file_path}

    @app.get("/new_service/{service_name:str}/")
    @app.post("/new_service/{service_name:str}/")
    @app.get("/new_service/{service_name:str}")
    @app.post("/new_service/{service_name:str}")
    async def new_service(service_name: str, request: Request):  # noqa: B008
        config.fastapi.service = service_name
        with tracer.start_span("span_with_new_service", service=service_name):
            # Generate a root span with the new service name. On span finish,
            # the service name will be added to the extra services queue.
            pass
        return HTMLResponse(service_name, 200)

    async def slow_numbers(minimum, maximum):
        for number in range(minimum, maximum):
            yield "%d" % number
            await asyncio.sleep(0.0625)

    @app.get("/stream/")
    async def stream():
        return StreamingResponse(slow_numbers(0, 10), media_type="text/html")

    @app.get("/rasp/{endpoint:str}/")
    @app.post("/rasp/{endpoint:str}/")
    @app.options("/rasp/{endpoint:str}/")
    async def rasp(endpoint: str, request: Request, db: sqlite3.Connection = Depends(get_db)):
        query_params = request.query_params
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
            return HTMLResponse("<\br>\n".join(res))
        elif endpoint == "ssrf":
            res = ["ssrf endpoint"]
            for param in query_params:
                urlname = ""
                if param.startswith("url"):
                    urlname = query_params[param]
                    if not urlname.startswith("http"):
                        urlname = f"http://{urlname}"
                try:
                    if param.startswith("url_urlopen_request"):
                        import urllib.request

                        request_urllib = urllib.request.Request(urlname, method="GET")
                        with urllib.request.urlopen(request_urllib, timeout=0.5) as f:
                            res.append(f"Url: {f.read()}")
                    elif param.startswith("url_urlopen_string"):
                        import urllib.request

                        with urllib.request.urlopen(urlname, timeout=0.5) as f:
                            res.append(f"Url: {f.read()}")
                    elif param.startswith("url_requests"):
                        import requests

                        r = requests.get(urlname, timeout=0.5)
                        res.append(f"Url: {r.text}")
                    elif param.startswith("url_httpx2_async"):
                        import httpx2

                        async with httpx2.AsyncClient() as client:
                            r = await client.get(urlname, timeout=0.5)
                            res.append(f"Url: {r.text}")
                    elif param.startswith("url_httpx2"):
                        import httpx2

                        r = httpx2.get(urlname, timeout=0.5)
                        res.append(f"Url: {r.text}")
                    elif param.startswith("url_httpx_async"):
                        import httpx

                        async with httpx.AsyncClient() as client:
                            r = await client.get(urlname, timeout=0.5)
                            res.append(f"Url: {r.text}")
                    elif param.startswith("url_httpx"):
                        import httpx

                        r = httpx.get(urlname, timeout=0.5)
                        res.append(f"Url: {r.text}")
                except Exception as e:
                    res.append(f"Error: {e}")
            tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
            return HTMLResponse("<\\br>\n".join(res))
        elif endpoint == "sql_injection":
            res = ["sql_injection endpoint"]
            for param in query_params:
                if param.startswith("user_id"):
                    user_id = query_params[param]
                try:
                    if param.startswith("user_id"):
                        cursor = db.execute(f"SELECT * FROM users WHERE id = {user_id}")
                        res.append(f"Url: {list(cursor)}")
                except Exception as e:
                    res.append(f"Error: {e}")
            tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
            return HTMLResponse("<\\br>\n".join(res))
        elif endpoint == "shell_injection":
            res = ["shell_injection endpoint"]
            for param in query_params:
                if param.startswith("cmd"):
                    cmd = query_params[param]
                    try:
                        if param.startswith("cmdsys"):
                            res.append(f"cmd stdout: {os.system(f'ls {cmd}')}")
                        else:
                            res.append(f"cmd stdout: {subprocess.run(f'ls {cmd}', shell=True, timeout=1)}")
                    except Exception as e:
                        res.append(f"Error: {e}")
            tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
            return HTMLResponse("<\\br>\n".join(res))
        elif endpoint == "command_injection":
            res = ["command_injection endpoint"]
            for param in query_params:
                if param.startswith("cmda"):
                    cmd = query_params[param]
                    try:
                        res.append(f"cmd stdout: {subprocess.run([cmd, '-c', '3', 'localhost'], timeout=0.25)}")
                    except Exception as e:
                        res.append(f"Error: {e}")
                elif param.startswith("cmds"):
                    cmd = query_params[param]
                    try:
                        res.append(f"cmd stdout: {subprocess.run(cmd, timeout=0.25)}")
                    except Exception as e:
                        res.append(f"Error: {e}")
            tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
            return HTMLResponse("<\\br>\n".join(res))
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return HTMLResponse(f"Unknown endpoint: {endpoint}")

    @app.get("/redirect/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_get(route: str, port: int, request: Request):
        import urllib.request

        url = f"http://127.0.0.1:{port}/{route}"
        try:
            request_urllib = urllib.request.Request(url, method="GET", headers={"TagRoute": route})
            with urllib.request.urlopen(request_urllib, timeout=DOWNSTREAM_HTTP_TIMEOUT) as f:
                payload = {"payload": f.read()}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.post("/redirect/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_post(route: str, port: int, request: Request):
        import urllib.request

        url = f"http://127.0.0.1:{port}/{route}"
        try:
            request_urllib = urllib.request.Request(
                url,
                method="POST",
                data=(await request.body()),
                headers={
                    "Content-Type": "application/json",
                    "TagRoute": route,
                },
            )
            with urllib.request.urlopen(request_urllib, timeout=DOWNSTREAM_HTTP_TIMEOUT) as f:
                payload = {"payload": f.read()}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.get("/redirect_requests/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_requests_get(route: str, port: int, request: Request):
        import requests

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            with requests.Session() as s:
                response = s.get(full_url, timeout=DOWNSTREAM_HTTP_TIMEOUT, headers={"TagRoute": route})
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.post("/redirect_requests/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_requests_post(route: str, port: int, request: Request):
        import requests

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            with requests.Session() as s:
                response = s.post(
                    full_url,
                    data=(await request.body()),
                    headers={"Content-Type": "application/json", "TagRoute": route},
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                )
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.get("/redirect_httpx2/{route:str}/{port:int}", response_class=JSONResponse)
    @app.get("/redirect_httpx/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_httpx_get(route: str, port: int, request: Request):
        if request.url.path.startswith("/redirect_httpx2/"):
            import httpx2 as httpx_client
        else:
            import httpx as httpx_client

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            with httpx_client.Client() as client:
                response = client.get(
                    full_url,
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                    headers={"TagRoute": route},
                    follow_redirects=True,
                )
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.post("/redirect_httpx2/{route:str}/{port:int}", response_class=JSONResponse)
    @app.post("/redirect_httpx/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_httpx_post(route: str, port: int, request: Request):
        if request.url.path.startswith("/redirect_httpx2/"):
            import httpx2 as httpx_client
        else:
            import httpx as httpx_client

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            with httpx_client.Client() as client:
                response = client.post(
                    full_url,
                    content=(await request.body()),
                    headers={"Content-Type": "application/json", "TagRoute": route},
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                    follow_redirects=True,
                )
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.get("/redirect_httpx2_async/{route:str}/{port:int}", response_class=JSONResponse)
    @app.get("/redirect_httpx_async/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_httpx_async_get(route: str, port: int, request: Request):
        if request.url.path.startswith("/redirect_httpx2_async/"):
            import httpx2 as httpx_client
        else:
            import httpx as httpx_client

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            async with httpx_client.AsyncClient() as client:
                response = await client.get(
                    full_url,
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                    headers={"TagRoute": route},
                    follow_redirects=True,
                )
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.post("/redirect_httpx2_async/{route:str}/{port:int}", response_class=JSONResponse)
    @app.post("/redirect_httpx_async/{route:str}/{port:int}", response_class=JSONResponse)
    async def redirect_httpx_async_post(route: str, port: int, request: Request):
        if request.url.path.startswith("/redirect_httpx2_async/"):
            import httpx2 as httpx_client
        else:
            import httpx as httpx_client

        full_url = f"http://127.0.0.1:{port}/{route}"
        try:
            async with httpx_client.AsyncClient() as client:
                response = await client.post(
                    full_url,
                    content=(await request.body()),
                    headers={"Content-Type": "application/json", "TagRoute": route},
                    timeout=DOWNSTREAM_HTTP_TIMEOUT,
                    follow_redirects=True,
                )
                payload = {"payload": response.text}
        except Exception as e:
            payload = {"error": repr(e)}
        return payload

    @app.get("/block_request/")
    async def block_request():
        from ddtrace.appsec.trace_utils import block_request as appsec_block_request

        appsec_block_request()
        return HTMLResponse("not blocked")

    @app.get("/exception-group-block")
    async def exception_group_block(request: Request):
        """Endpoint to test that BlockingException wrapped in BaseExceptionGroup is properly handled."""
        if sys.version_info < (3, 11) or request.query_params.get("block") != "true":
            return HTMLResponse("ok", status_code=200)

        from ddtrace.appsec._utils import Block_config
        from ddtrace.internal._exceptions import BlockingException

        raise BaseExceptionGroup("test", [BlockingException(Block_config())])  # noqa: F821

    @app.get("/login/")
    async def login_user(request: Request):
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

        def login(user_id: str, username: str) -> None:
            """login user"""
            appsec_trace_utils.track_user_login_success_event(
                tracer, user_id=user_id, login_events_mode="auto", login=username
            )

        username = request.query_params.get("username", "")
        password = request.query_params.get("password", "")
        user_id = authenticate(username=username, password=password)
        if user_id is not None:
            login(user_id, username)
            return HTMLResponse("OK")
        return HTMLResponse("login failure", status_code=401)

    @app.get("/login_sdk/")
    async def login_user_sdk(request: Request):
        """manual instrumentation login endpoint using SDK V2"""
        try:
            from ddtrace.appsec import track_user_sdk
        except ImportError:
            return HTMLResponse("SDK V2 not available", status_code=422)

        USERS = {
            "test": {"email": "testuser@ddog.com", "password": "1234", "name": "test", "id": "social-security-id"},
            "testuuid": {
                "email": "testuseruuid@ddog.com",
                "password": "1234",
                "name": "testuuid",
                "id": "591dc126-8431-4d0f-9509-b23318d3dce4",
            },
        }
        metadata = json.loads(request.query_params.get("metadata", "{}"))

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

        username = request.query_params.get("username", "")
        password = request.query_params.get("password", "")
        user_id = authenticate(username=username, password=password)
        if user_id is not None:
            login(user_id, username)
            return HTMLResponse("OK")
        return HTMLResponse("login failure", status_code=401)

    return app
