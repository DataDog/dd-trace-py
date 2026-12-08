import msgpack
import pytest

from ddtrace.internal.native._msgpack import packb
from ddtrace.internal.native._msgpack import unpackb


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        127,
        128,
        2**16,
        2**32,
        2**64 - 1,
        -1,
        -32,
        -33,
        -(2**15) - 1,
        -(2**31) - 1,
        -(2**63),
        0.0,
        -2.25,
        float("inf"),
        "",
        "é" * 40,
        "x" * 2**16,
        b"",
        b"\x00" * 300,
        b"z" * 2**16,
        [],
        [1, [2, [3]]],
        list(range(2**16)),
        {},
        {"a": 1, 2: "int key", None: "nil key", 2.5: b"float key"},
        {str(i): [i] for i in range(2**16)},
        {"triggers": [{"rule": {"id": "r1"}, "matches": [{"v": 1}, {}]}], "blocked": True},
    ],
)
def test_unpackb_round_trips_packb(value):
    encoded = packb(value)
    decoded = unpackb(encoded)
    assert decoded == value
    assert type(decoded) is type(value)
    assert decoded == msgpack.unpackb(encoded, raw=False, strict_map_key=False)


def test_unpackb_reads_what_packb_does_not_emit():
    # float32 and the shorter int encodings come from other packers.
    assert unpackb(msgpack.packb(1.5, use_single_float=True)) == 1.5
    for value in (-200, 300, -70000, 2**40, -(2**40)):
        assert unpackb(msgpack.packb(value)) == value


def test_unpackb_reads_the_placeholder_the_packer_writes_for_unsupported_types():
    assert unpackb(packb({"t": [(1, 2)]})) == {"t": ["Can not serialize [tuple] object"]}


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\x92\x01", id="truncated-array"),
        pytest.param(b"\xd9\x05ab", id="truncated-str"),
        pytest.param(b"\xdd\xff\xff\xff\xff", id="array-length-past-the-end"),
        pytest.param(b"\x01\x02", id="trailing-bytes"),
        pytest.param(b"\xc7\x01\x01a", id="ext-type"),
        pytest.param(b"\xa2\xff\xfe", id="invalid-utf8"),
        pytest.param(b"\x91" * 600 + b"\xc0", id="too-deep"),
    ],
)
def test_unpackb_rejects_malformed_data(data):
    with pytest.raises(ValueError):
        unpackb(data)


def test_unpackb_accepts_only_bytes():
    with pytest.raises(TypeError):
        unpackb(None)
    with pytest.raises(TypeError):
        unpackb(bytearray(b"\xc0"))
