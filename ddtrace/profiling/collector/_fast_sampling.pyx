import cython
from libc.stdint cimport UINT64_MAX
from libc.stdint cimport uint64_t

import os as _os


@cython.final
cdef class GeometricSampler:
    """Geometric sampling-gap generator for the exception collector.

    sample(mean) returns the number of events until the next sampled one when
    each event is sampled independently with probability 1 / mean, clamped to
    UINT64_MAX / 2. The draw itself lives in _sampling_gap.h, which other collectors
    can include directly.

    Each instance owns its RNG state, seeded from os.urandom at construction, so
    separate instances give independent sequences and a profiler restarted after
    fork starts fresh. sample() updates that state without locking: calls on one
    instance must not run concurrently (the GIL serializes them on default builds).

    Declared in _fast_sampling.pxd so the exception collector can call sample()
    from C without a Python method call.
    """

    def __init__(self) -> None:
        dd_sampling_rng_seed(&self._rng, int.from_bytes(_os.urandom(8), "little"))

    cpdef uint64_t sample(self, double mean):
        return dd_sampling_next_gap(&self._rng, mean, UINT64_MAX // 2)
