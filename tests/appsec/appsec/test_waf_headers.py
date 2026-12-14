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
    second = ["c", "d"]

    assert normalize_waf_headers({"X-Foo": "a", "x-foo": ["b", "c"]}) == {"x-foo": ["a", "b", "c"]}
    assert normalize_waf_headers({"X-Foo": first, "x-foo": "c"}) == {"x-foo": ["a", "b", "c"]}
    assert normalize_waf_headers({"X-Foo": first, "x-foo": second}) == {"x-foo": ["a", "b", "c", "d"]}
    assert first == ["a", "b"]
    assert second == ["c", "d"]


def test_normalize_waf_headers_handles_bytes_names():
    raw = {b"Location": b"/a", "location": "/b", b"Cookie": b"s=1", b"Set-Cookie": b"t=2"}

    assert normalize_waf_headers(raw, strip_cookies=True) == {"location": [b"/a", "/b"]}
    assert normalize_waf_headers(raw, strip_cookies=False) == {
        "location": [b"/a", "/b"],
        "cookie": b"s=1",
        "set-cookie": b"t=2",
    }


def test_normalize_waf_headers_handles_none_pairs_and_items_objects():
    class _ItemsOnly:
        def items(self):
            return [("Location", "/next"), ("X-Dup", "1"), ("x-dup", "2")]

    for empty in (None, {}, []):
        assert normalize_waf_headers(empty) == {}

    assert normalize_waf_headers([("X-Ok", "1"), ("x-ok", "2")]) == {"x-ok": ["1", "2"]}
    assert normalize_waf_headers([(b"Content-Type", b"text/html"), (b"Set-Cookie", b"a=1")]) == {
        "content-type": b"text/html"
    }
    assert normalize_waf_headers(_ItemsOnly()) == {"location": "/next", "x-dup": ["1", "2"]}
