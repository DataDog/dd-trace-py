"""Checks shared by the with_raw_response tests of Chat Completions and Responses."""

import json


def assert_raw_reply_still_readable(raw) -> None:
    """The contrib parsed the wrapper for AI Guard: the caller gets that same reply, and the raw body stays readable."""
    reply = raw.parse()
    assert raw.parse() is reply
    # The SDK read the whole body before returning, so nothing is left to consume.
    assert raw.http_response.is_closed
    assert json.loads(raw.text)["id"] == json.loads(raw.content)["id"] == raw.http_response.json()["id"] == reply.id
    assert raw.headers["content-type"] == "application/json"
