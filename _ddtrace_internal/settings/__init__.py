"""Environment accessor package.

Extracted from dd-trace-py (``ddtrace/internal/settings/__init__.py`` at
DataDog/dd-trace-py@ecd81cb2f51e6af73d15225c6292bdac1fadf07d).
"""

from .env import dd_environ as env


__all__ = ["env"]
