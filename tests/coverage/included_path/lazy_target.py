"""Fixture module whose import-time data is consumed without executing its code."""

TABLE = ("alpha", "beta")


def use_table():
    return TABLE
