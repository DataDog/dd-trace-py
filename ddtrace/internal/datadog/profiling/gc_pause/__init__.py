# _gc_pause only builds where ddup does. See ../ddup/__init__.py for is_available and
# failure_msg: the GC Time collector checks is_available before it starts.
is_available: bool = False
failure_msg: str = ""


try:
    from ._gc_pause import *  # noqa: F403, F401

    is_available = True

except Exception as e:
    failure_msg = str(e)
