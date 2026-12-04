"""
Implementation of Fowler/Noll/Vo hash algorithm in pure Python.
See http://isthe.com/chongo/tech/comp/fnv/


Extracted from dd-trace-py (``ddtrace/internal/utils/fnv.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

FNV_64_PRIME = 0x100000001B3
FNV1_64_INIT = 0xCBF29CE484222325


def _get_byte(c: int) -> int:
    return c


def fnv(data, hval_init, fnv_prime, fnv_size):
    # type: (bytes, int, int, int) -> int
    """
    Core FNV hash algorithm used in FNV0 and FNV1.
    """
    hval = hval_init
    for byte in data:
        hval = (hval * fnv_prime) % fnv_size
        hval = hval ^ _get_byte(byte)
    return hval


def fnv1_64(data):
    # type: (bytes) -> int
    """
    Returns the 64 bit FNV-1 hash value for the given data.
    """
    return fnv(data, FNV1_64_INIT, FNV_64_PRIME, 2**64)
