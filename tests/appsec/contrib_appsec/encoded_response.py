import gzip
import json
import zlib


_ENCODERS = {"gzip": gzip.compress, "deflate": zlib.compress}


def encode_json_body(body: dict, coding: str) -> bytes:
    return _ENCODERS[coding](json.dumps(body).encode())
