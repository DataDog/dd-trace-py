import niquests

from ddtrace import config
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool


# config._add is not annotated yet.
config._add(  # type: ignore[no-untyped-call]
    "niquests",
    {
        "distributed_tracing": asbool(env.get("DD_NIQUESTS_DISTRIBUTED_TRACING", default=True)),
        "split_by_domain": asbool(env.get("DD_NIQUESTS_SPLIT_BY_DOMAIN", default=False)),
        "default_http_tag_query_string": config._http_client_tag_query_string,
    },
)


def get_version() -> str:
    return getattr(niquests, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"niquests": ">=3.5.0"}


def patch() -> None:
    if getattr(niquests, "_datadog_patch", False):
        return
    niquests._datadog_patch = True


def unpatch() -> None:
    if not getattr(niquests, "_datadog_patch", False):
        return
    niquests._datadog_patch = False
