import cython
from libc.stdint cimport uint64_t


cdef extern from "_sampling_gap.h":
    ctypedef struct dd_sampling_rng_t:
        pass
    void dd_sampling_rng_seed(dd_sampling_rng_t* rng, uint64_t seed) nogil
    uint64_t dd_sampling_next_gap(dd_sampling_rng_t* rng, double mean, uint64_t max_gap) nogil


@cython.final
cdef class GeometricSampler:
    cdef dd_sampling_rng_t _rng
    cpdef uint64_t sample(self, double mean)
