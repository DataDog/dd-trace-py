from types import SimpleNamespace

from django.test.client import RequestFactory
import pytest

from ddtrace.contrib.internal.django import database
from ddtrace.contrib.internal.django.utils import DJANGO22
from ddtrace.contrib.internal.django.utils import _get_request_headers
from ddtrace.internal.schema import schematize_service_name
from tests.utils import override_config


@pytest.mark.skipif(DJANGO22, reason="We only parse environ/headers on Django < 2.2.0")
@pytest.mark.parametrize(
    "meta,expected",
    [
        ({}, {}),
        # This is a regression for #6284
        # DEV: We were checking for `HTTP` prefix for headers instead of `HTTP_` which is required
        ({"HTTPS": "on"}, {}),
        ({"HTTP_HEADER": "value"}, {"Header": "value"}),
    ],
)
def test_get_request_headers(meta, expected):
    factory = RequestFactory()
    request = factory.get("/")
    request.META = meta

    headers = _get_request_headers(request)
    assert headers == expected


def test_database_connection_metadata_isolation():
    cursors = []
    for alias in ("primary", "replica"):
        connection = SimpleNamespace(
            alias=alias,
            vendor="sqlite",
            settings_dict={"NAME": alias, "HOST": alias, "PORT": "1234", "USER": alias},
        )
        cursor = database.cursor(lambda conn: SimpleNamespace(cursor=object()), (connection,), {})
        cursors.append(cursor)
    for alias, cursor in zip(("primary", "replica"), cursors):
        assert cursor._self_config._default_service == database.get_conn_service_name(alias)
        assert cursor._self_db_tags["django.db.alias"] == alias
        assert cursor._self_db_tags["db.name"] == alias
        assert cursor._self_db_tags["out.host"] == alias
    assert cursors[0]._self_db_tags is not cursors[1]._self_db_tags


@pytest.fixture
def database_connection_class():
    class Connection:
        alias = "snapshot"
        vendor = "sqlite"

        def __init__(self):
            self.settings_dict = {"NAME": "original", "HOST": "original-host", "PORT": "1234", "USER": "original-user"}

        def cursor(self):
            return SimpleNamespace(cursor=object(), execute=lambda query: query, rowcount=1)

    return Connection


@pytest.mark.parametrize("config_key", ["database_service_name_prefix", "database_service_name"])
def test_database_connection_service_snapshot(database_connection_class, test_spans, config_key):
    with override_config(
        "django", {"database_service_name_prefix": "", "database_service_name": "", config_key: "before-"}
    ):
        connection = database.get_connection(lambda: database_connection_class(), (), {})
        expected_service = (
            "before-" if config_key == "database_service_name" else schematize_service_name("before-snapshotdb")
        )
        with override_config("django", {config_key: "after-"}):
            assert connection.cursor().execute("SELECT 1") == "SELECT 1"

    spans = test_spans.get_spans()
    assert len(spans) == 1
    assert spans[0].service == expected_service


def test_database_connection_metadata_snapshot(database_connection_class, test_spans):
    connection = database.get_connection(lambda: database_connection_class(), (), {})
    connection.settings_dict.update(NAME="changed", HOST="changed-host", PORT="4321", USER="changed-user")
    assert connection.cursor().execute("SELECT 1") == "SELECT 1"

    database.patch_conn(connection)
    assert connection.cursor().execute("SELECT 2") == "SELECT 2"

    spans = test_spans.get_spans()
    assert len(spans) == 2
    for span, name, host, port, user in (
        (spans[0], "original", "original-host", "1234", "original-user"),
        (spans[1], "changed", "changed-host", "4321", "changed-user"),
    ):
        assert span.get_tag("db.name") == name
        assert span.get_tag("out.host") == host
        assert span.get_metric("network.destination.port") == int(port)
        assert span.get_tag("db.user") == user


def test_database_connection_metadata_lazy_snapshot(database_connection_class):
    database.patch_conn(database_connection_class())
    connection = database_connection_class()
    first_cursor = connection.cursor()
    connection.settings_dict["NAME"] = "changed"
    second_cursor = connection.cursor()

    assert first_cursor._self_db_tags["db.name"] == "original"
    assert second_cursor._self_db_tags["db.name"] == "original"
