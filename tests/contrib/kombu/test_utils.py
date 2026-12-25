from types import SimpleNamespace
from unittest import mock

import kombu
import pytest

from ddtrace.contrib.internal.kombu import utils
from ddtrace.ext import kombu as kombux
from ddtrace.ext import net


def _fake_connection(hostname, port, virtual_host="/"):
    # Mimic kombu.Connection: ``host`` joins hostname and port with ':'.
    return SimpleNamespace(
        hostname=hostname,
        port=port,
        host=f"{hostname}:{port}",
        virtual_host=virtual_host,
    )


@pytest.mark.parametrize(
    "hostname,port,expected_port",
    [
        ("127.0.0.1", 5672, 5672),
        ("::1", 5672, 5672),
        ("localhost", 5672, 5672),
        ("localhost", "5672", 5672),
    ],
)
def test_extract_conn_tags_from_connection_fields(hostname, port, expected_port):
    conn = _fake_connection(hostname, port)

    result = utils.extract_conn_tags(conn)

    assert result == {
        net.TARGET_HOST: hostname,
        net.TARGET_PORT: expected_port,
        kombux.VHOST: "/",
    }


@pytest.mark.parametrize(
    "url,expected_host,expected_port",
    [
        ("amqp://guest:guest@127.0.0.1:5672//", "127.0.0.1", 5672),
        ("amqp://guest:guest@[::1]:5672//", "::1", 5672),
    ],
)
def test_extract_conn_tags_kombu_connection(url, expected_host, expected_port):
    conn = kombu.Connection(url)

    result = utils.extract_conn_tags(conn)

    assert result[net.TARGET_HOST] == expected_host
    assert result[net.TARGET_PORT] == expected_port
    assert result[kombux.VHOST] == "/"


def test_extract_conn_tags_missing_connection_fields():
    conn = mock.Mock(spec=[])

    assert utils.extract_conn_tags(conn) == {}
