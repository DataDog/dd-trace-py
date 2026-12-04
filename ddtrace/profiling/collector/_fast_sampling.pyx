from libc.stdint cimport uint64_t

cdef extern from "_sampling_gap.h":
    int dd_geometric_sampling_gap(double mean, double uniform) nogil

cdef uint64_t SPLITMIX_INC = 0x9E3779B97F4A7C15ULL
cdef uint64_t SPLITMIX_MUL1 = 0xBF58476D1CE4E5B9ULL
cdef uint64_t SPLITMIX_MUL2 = 0x94D049BB133111EBULL
cdef double INV_2_53 = 1.0 / 9007199254740992.0

import os as _os

# SplitMix64: Taken from https://prng.di.unimi.it/splitmix64.c
cdef inline uint64_t _splitmix64(uint64_t* state):
    cdef uint64_t z
    state[0] = state[0] + SPLITMIX_INC
    z = state[0]
    z = (z ^ (z >> 30)) * SPLITMIX_MUL1
    z = (z ^ (z >> 27)) * SPLITMIX_MUL2
    return z ^ (z >> 31)

# Convert to double in (0, 1]: never 0, so log() of it is finite.
cdef inline double _uniform(uint64_t* state):
    cdef uint64_t x = _splitmix64(state) >> 11
    return (<double>x + 0.5) * INV_2_53


cdef class GeometricSampler:
    """Geometric sampling-gap generator with per-instance RNG state.

    sample(mean) returns the number of events until the next sampled one when
    each event is sampled independently with probability 1 / mean.

    Each instance maintains its own SplitMix64 state, seeded from os.urandom
    at construction. This ensures that separate callers get independent
    sequences, and that state is fresh after fork (when the profiler is
    restarted and a new instance is created).

    This sampler is only intended to be used with the exception profile
    collector
    """
    cdef uint64_t _state

    def __init__(self) -> None:
        self._state = int.from_bytes(_os.urandom(8), "little")

    cpdef int sample(self, double mean):
        return dd_geometric_sampling_gap(mean, _uniform(&self._state))
