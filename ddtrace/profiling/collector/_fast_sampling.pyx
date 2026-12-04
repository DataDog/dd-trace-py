from libc.limits cimport INT_MAX
from libc.stdint cimport uint64_t

cdef extern from "_sampling_gap.h":
    ctypedef struct dd_sampling_rng_t:
        pass
    void dd_sampling_rng_seed(dd_sampling_rng_t* rng, uint64_t seed) nogil
    uint64_t dd_sampling_next_gap(dd_sampling_rng_t* rng, double mean, uint64_t max_gap) nogil

import os as _os


cdef class GeometricSampler:
    """Geometric sampling-gap generator with per-instance RNG state.

    sample(mean) returns the number of events until the next sampled one when
    each event is sampled independently with probability 1 / mean.

    Each instance owns its RNG state, seeded from os.urandom at construction.
    This ensures that separate callers get independent sequences, and that
    state is fresh after fork (when the profiler is restarted and a new
    instance is created).

    This sampler is only intended to be used with the exception profile
    collector
    """
    cdef dd_sampling_rng_t _rng

    def __init__(self) -> None:
        dd_sampling_rng_seed(&self._rng, int.from_bytes(_os.urandom(8), "little"))

    cpdef int sample(self, double mean):
        return <int>dd_sampling_next_gap(&self._rng, mean, INT_MAX)
