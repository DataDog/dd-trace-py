from ddtrace.appsec._waf_headers import normalize_waf_headers


def test_normalize_waf_headers():
    transformed = normalize_waf_headers(
        {
            "hello": "world",
            "Foo": "bar1",
            "foo": "bar2",
            "fOO": "bar3",
            "BAR": "baz",
            "COOKIE": "secret",
        },
    )
    assert set(transformed.keys()) == {"hello", "bar", "foo"}
    assert transformed["hello"] == "world"
    assert transformed["bar"] == "baz"
    assert set(transformed["foo"]) == {"bar1", "bar2", "bar3"}


def test_normalize_waf_headers_merges_lists_without_nesting_or_mutating():
    first = ["a", "b"]

    assert normalize_waf_headers({"X-Foo": first, "x-foo": ["c"], "X-FOO": "d"}) == {"x-foo": ["a", "b", "c", "d"]}
    assert first == ["a", "b"]


def test_normalize_waf_headers_decodes_bytes_names():
    raw = {b"Location": b"/a", "location": "/b", b"Cookie": b"s=1", b"Set-Cookie": b"t=2"}

    assert normalize_waf_headers(raw) == {"location": [b"/a", "/b"]}


def test_normalize_waf_headers_accepts_none_and_pairs():
    assert normalize_waf_headers(None) == {}
    assert normalize_waf_headers([("X-Ok", "1"), ("x-ok", "2")]) == {"x-ok": ["1", "2"]}
