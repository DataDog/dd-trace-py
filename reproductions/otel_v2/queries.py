def select_value(value: str) -> str:
    """Deliberately concatenate input so the local demo exercises automatic IAST propagation."""
    return "SELECT '" + value + "'::text"
