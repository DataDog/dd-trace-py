from types import SimpleNamespace

from ddtrace.contrib.internal.kombu.utils import extract_conn_tags
from ddtrace.ext import kombu as kombux
from ddtrace.ext import net


def test_extract_conn_tags_ipv4_and_ipv6():
    assert extract_conn_tags(SimpleNamespace(host="127.0.0.1:5672", virtual_host="/")) == {
        net.TARGET_HOST: "127.0.0.1",
        net.TARGET_PORT: 5672,
        kombux.VHOST: "/",
    }
    assert extract_conn_tags(SimpleNamespace(host="::1:5672", virtual_host="/")) == {
        net.TARGET_HOST: "::1",
        net.TARGET_PORT: 5672,
        kombux.VHOST: "/",
    }
    assert extract_conn_tags(SimpleNamespace(host="[::1]:5672", virtual_host="/")) == {
        net.TARGET_HOST: "::1",
        net.TARGET_PORT: 5672,
        kombux.VHOST: "/",
    }
    assert extract_conn_tags(SimpleNamespace(host="localhost", virtual_host="/")) == {
        net.TARGET_HOST: "localhost",
        kombux.VHOST: "/",
    }
