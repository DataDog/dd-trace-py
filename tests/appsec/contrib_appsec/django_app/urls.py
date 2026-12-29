import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import Optional

import django
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.http import FileResponse
from django.http import HttpResponse
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

import ddtrace.constants
from ddtrace.trace import tracer
from tests.appsec.contrib_appsec.encoded_response import encode_json_body


# django.conf.urls.url was deprecated in django 3 and removed in django 4
DOWNSTREAM_HTTP_TIMEOUT = 2.0

if django.VERSION < (4, 0, 0):
    from django.conf.urls import url as handler
else:
    from django.urls import re_path as handler

if django.VERSION >= (2, 0, 0):
    from django.urls import path
else:
    from django.conf.urls import url as path


# for user events


# creating users at start


@csrf_exempt
@require_http_methods(["GET", "TRACE", "POST", "OPTIONS"])
def healthcheck(request):
    return HttpResponse("ok ASM", status=200)


@csrf_exempt
def multi_view(request, param_int=0, param_str=""):
    query_params = request.GET.dict()
    body = {
        "path_params": {"param_int": param_int, "param_str": param_str},
        "query_params": query_params,
        "cookies": dict(request.COOKIES),
        "body": request.body.decode("utf-8"),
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
        json_response = HttpResponse(encode_json_body(body, coding), status=status, content_type="application/json")
    else:
        json_response = JsonResponse(body, status=status)
    # setting headers in the response with compatibility for django < 4.0
    for k, v in response_headers.items():
        json_response[k] = v
    return json_response


DB = sqlite3.connect(":memory:")
DB.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT)")
DB.execute("INSERT INTO users (id, name) VALUES ('1_secret_id', 'Alice')")
DB.execute("INSERT INTO users (id, name) VALUES ('2_secret_id', 'Bob')")
DB.execute("INSERT INTO users (id, name) VALUES ('3_secret_id', 'Christophe')")


@csrf_exempt
def rasp(request, endpoint: str):
    query_params = request.GET.dict()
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
        return HttpResponse("<\br>\n".join(res))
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

                        request = urllib.request.Request(urlname)
                        with urllib.request.urlopen(request, timeout=0.15) as f:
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
        return HttpResponse("<\\br>\n".join(res))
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
        return HttpResponse("<\\br>\n".join(res))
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
        return HttpResponse("<\\br>\n".join(res))
    elif endpoint == "command_injection":
        res = ["command_injection endpoint"]
        for param in query_params:
            if param.startswith("cmda"):
                cmd = query_params[param]
                try:
                    res.append(f"cmd stdout: {subprocess.run([cmd, '-c', '3', 'localhost'], timeout=0.5)}")
                except Exception as e:
                    res.append(f"Error: {e}")
            elif param.startswith("cmds"):
                cmd = query_params[param]
                try:
                    res.append(f"cmd stdout: {subprocess.run(cmd, timeout=0.5)}")
                except Exception as e:
                    res.append(f"Error: {e}")
        tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
        return HttpResponse("<\\br>\n".join(res))
    tracer.current_span()._service_entry_span.set_tag("rasp.request.done", endpoint)
    return HttpResponse(f"Unknown endpoint: {endpoint}")


@csrf_exempt
def redirect(request, route: str, port: int):
    import urllib.request

    url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.body.decode()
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
    return JsonResponse(payload)


@csrf_exempt
def redirect_requests(request, route: str, port: int):
    import requests

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.body.decode()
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
    return JsonResponse(payload)


@csrf_exempt
def redirect_httpx(request, route: str, port: int):
    if request.path.startswith("/redirect_httpx2/"):
        import httpx2 as httpx_client
    else:
        import httpx as httpx_client

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.body.decode()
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
    return JsonResponse(payload)


@csrf_exempt
def redirect_httpx_async(request, route: str, port: int):
    import asyncio

    if request.path.startswith("/redirect_httpx2_async/"):
        import httpx2 as httpx_client
    else:
        import httpx as httpx_client

    full_url = f"http://127.0.0.1:{port}/{route}"
    body_str = request.body.decode()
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
    return JsonResponse(payload)


@csrf_exempt
def login_user(request):
    from django.contrib.auth import authenticate
    from django.contrib.auth import get_user_model
    from django.contrib.auth import login

    for username, email, passwd, last_name, user_id in [
        ("test", "testuser@ddog.com", "1234", "test", "social-security-id"),
        ("testuuid", "testuseruuid@ddog.com", "1234", "testuuid", "591dc126-8431-4d0f-9509-b23318d3dce4"),
    ]:
        try:
            CustomUser = get_user_model()
            if not CustomUser.objects.filter(id=user_id).exists():
                user = CustomUser.objects.create_user(username, email, passwd, last_name=last_name, id=user_id)
                user.save()
        except Exception:
            pass

    username = request.GET.get("username", "")
    password = request.GET.get("password", "")
    user = authenticate(username=username, password=password)
    if user is not None:
        login(request, user)
        return HttpResponse("OK")
    return HttpResponse("login failure", status=401)


@csrf_exempt
def login_user_sdk(request):
    """manual instrumentation login endpoint using SDK V2"""
    try:
        from ddtrace.appsec import track_user_sdk
    except ImportError:
        return HttpResponse("SDK V2 not available", status=422)

    USERS = {
        "test": {"email": "testuser@ddog.com", "password": "1234", "name": "test", "id": "social-security-id"},
        "testuuid": {
            "email": "testuseruuid@ddog.com",
            "password": "1234",
            "name": "testuuid",
            "id": "591dc126-8431-4d0f-9509-b23318d3dce4",
        },
    }
    metadata = json.loads(request.GET.get("metadata", "{}"))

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

    username = request.GET.get("username", "")
    password = request.GET.get("password", "")
    user_id = authenticate(username=username, password=password)
    if user_id is not None:
        login(user_id, username)
        return HttpResponse("OK")
    return HttpResponse("login failure", status=401)


def block_request(request):
    from ddtrace.appsec.trace_utils import block_request as appsec_block_request

    appsec_block_request()
    return HttpResponse("not blocked")


@csrf_exempt
def exception_group_block(request):
    """Endpoint to test that BlockingException wrapped in BaseExceptionGroup is properly handled."""
    if sys.version_info < (3, 11) or request.GET.get("block") != "true":
        return HttpResponse("ok", status=200)

    from ddtrace.appsec._utils import Block_config
    from ddtrace.internal._exceptions import BlockingException

    raise BaseExceptionGroup("test", [BlockingException(Block_config())])  # noqa: F821


@csrf_exempt
def multi_param_segment(request, first: str, last: str):
    return JsonResponse({"first": first, "last": last})


@csrf_exempt
def files_catch_all(request, file_path: str):
    return JsonResponse({"file_path": file_path})


@csrf_exempt
def new_service(request, service_name: str):
    ddtrace.config.django.service = service_name
    with tracer.start_span("span_with_new_service", service=service_name):
        # Generate a root span with the new service name. On span finish,
        # the service name will be added to the extra services queue.
        pass
    return HttpResponse(service_name, status=200)


def send_file(request):
    f = tempfile.NamedTemporaryFile()
    f.write(b"Stream Hello World!" * 100)
    return FileResponse(f, content_type="text/plain")


def authenticated_view(request):
    """
    This view can be used to test requests with an authenticated user. Create a
    user with a default username, save it and then use this user to log in.
    Always returns a 200.
    """

    user = User(username="Jane Doe")
    user.save()
    login(request, user)
    return HttpResponse(status=200)


def shutdown(request):
    # Endpoint used to flush traces to the agent when doing snapshots.
    tracer.shutdown()
    return HttpResponse(status=200)


urlpatterns = [
    handler(r"^$", healthcheck),
    handler(r"^asm/?$", multi_view),
]

if django.VERSION >= (2, 0, 0):
    urlpatterns += [
        path("asm/<int:param_int>/<str:param_str>/", multi_view, name="multi_view"),
        path("asm/<int:param_int>/<str:param_str>", multi_view, name="multi_view"),
        path("new_service/<str:service_name>/", new_service, name="new_service"),
        path("new_service/<str:service_name>", new_service, name="new_service"),
        path("rasp/<str:endpoint>/", rasp, name="rasp"),
        path("rasp/<str:endpoint>", rasp, name="rasp"),
        path("redirect/<str:route>/<int:port>", redirect, name="redirect"),
        path("redirect_requests/<str:route>/<int:port>", redirect_requests, name="redirect_requests"),
        path("redirect_httpx/<str:route>/<int:port>", redirect_httpx, name="redirect_httpx"),
        path("redirect_httpx2/<str:route>/<int:port>", redirect_httpx, name="redirect_httpx2"),
        path("redirect_httpx_async/<str:route>/<int:port>", redirect_httpx_async, name="redirect_httpx_async"),
        path("redirect_httpx2_async/<str:route>/<int:port>", redirect_httpx_async, name="redirect_httpx2_async"),
        path(route="login/", view=login_user, name="login"),
        path("login", login_user, name="login"),
        path("login_sdk/", login_user_sdk, name="login_sdk"),
        path("login_sdk", login_user_sdk, name="login_sdk"),
        path("block_request/", block_request, name="block_request"),
        path("exception-group-block", exception_group_block, name="exception_group_block"),
        # RFC-1103 normalized-route coverage: multi-param-in-segment (rule 5) and `<path:...>` catch-all (rule 5).
        path("multi-param/<str:first>.<str:last>/", multi_param_segment, name="multi_param_segment"),
        path("files/<path:file_path>", files_catch_all, name="files_catch_all"),
    ]
else:
    urlpatterns += [
        path(r"asm/(?P<param_int>[0-9]{4})/(?P<param_str>\w+)/$", multi_view, name="multi_view"),
        path(r"asm/(?P<param_int>[0-9]{4})/(?P<param_str>\w+)$", multi_view, name="multi_view"),
        path(r"new_service/(?P<service_name>\w+)/$", new_service, name="new_service"),
        path(r"new_service/(?P<service_name>\w+)$", new_service, name="new_service"),
        path(r"rasp/(?P<endpoint>\w+)/$", new_service, name="rasp"),
        path(r"rasp/(?P<endpoint>\w+)$", new_service, name="rasp"),
        path(r"redirect/(?P<route>[^/]+)/(?P<port>[0-9]+)$", redirect, name="redirect"),
        path(r"redirect_requests/(?P<route>[^/]+)/(?P<port>[0-9]+)$", redirect_requests, name="redirect_requests"),
        path(r"redirect_httpx/(?P<route>[^/]+)/(?P<port>[0-9]+)$", redirect_httpx, name="redirect_httpx"),
        path(r"redirect_httpx2/(?P<route>[^/]+)/(?P<port>[0-9]+)$", redirect_httpx, name="redirect_httpx2"),
        path(
            r"redirect_httpx_async/(?P<route>[^/]+)/(?P<port>[0-9]+)$",
            redirect_httpx_async,
            name="redirect_httpx_async",
        ),
        path(
            r"redirect_httpx2_async/(?P<route>[^/]+)/(?P<port>[0-9]+)$",
            redirect_httpx_async,
            name="redirect_httpx2_async",
        ),
        path("login/", login_user, name="login"),
        path("login", login_user, name="login"),
        path("block_request/", block_request, name="block_request"),
        path("exception-group-block", exception_group_block, name="exception_group_block"),
    ]
