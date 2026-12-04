#ifndef DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H
#define DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H

/* Sampling-gap draw shared by the profiler collectors. Plain C so it can be included from
 * Cython-generated C and from C++. */

#include <math.h>
#include <stdint.h>

/* SplitMix64 (https://prng.di.unimi.it/splitmix64.c). Each sampler owns one; there is no global state,
 * so it needs no locks and is safe to use and reseed after fork. */
typedef struct
{
    uint64_t state;
} dd_sampling_rng_t;

static inline void
dd_sampling_rng_seed(dd_sampling_rng_t* rng, uint64_t seed)
{
    rng->state = seed;
}

static inline uint64_t
dd_sampling_rng_next(dd_sampling_rng_t* rng)
{
    uint64_t z = (rng->state += 0x9E3779B97F4A7C15ULL);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

/* Uniform in (0, 1): never 0, so log() of it is finite. */
static inline double
dd_sampling_uniform(dd_sampling_rng_t* rng)
{
    return ((double)(dd_sampling_rng_next(rng) >> 11) + 0.5) * (1.0 / 9007199254740992.0);
}

/* Return the number of events (e.g. exceptions, or allocated bytes) until the next sampled one
 * when every event is sampled independently with probability 1 / mean.
 *
 * The gap is geometric on {1, 2, ...} with expectation mean, drawn by inverse transform:
 * 1 + floor(log(uniform) / log(1 - 1 / mean)). Weighting each sample by mean therefore keeps
 * counts unbiased. log1p keeps the denominator accurate when mean is large.
 *
 * Returns 0 when mean is NaN, infinite or not positive, 1 when mean <= 1 (every event is
 * sampled), and clamps the result to max_gap. */
static inline uint64_t
dd_sampling_next_gap(dd_sampling_rng_t* rng, double mean, uint64_t max_gap)
{
    double gap;

    /* Also rejects NaN, since every comparison with NaN is false. */
    if (!(mean > 0.0 && mean < INFINITY)) {
        return 0;
    }
    if (mean <= 1.0) {
        return 1;
    }

    /* Both logs are negative, so gap >= 1; it is +inf when the quotient overflows. */
    gap = 1.0 + floor(log(dd_sampling_uniform(rng)) / log1p(-1.0 / mean));
    /* Clamp before the cast: converting an out-of-range double to an integer is undefined. */
    return gap < (double)max_gap ? (uint64_t)gap : max_gap;
}

#endif /* DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H */
