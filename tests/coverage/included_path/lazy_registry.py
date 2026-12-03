"""Registry-style fixture: imports targets through a computed module name."""

_loaded = {}


def load(name):
    if name not in _loaded:
        # No constant import operand here: the static bytecode scan cannot see which
        # module this imports (pygments' _load_lexers does exactly the same).
        _loaded[name] = __import__(
            "tests.coverage.included_path." + name,
            None,
            None,
            ["__all__"],
        )
    return _loaded[name]
