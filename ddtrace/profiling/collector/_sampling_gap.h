#ifndef DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H
#define DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H

/* Sampling-gap draw shared by the profiler collectors. Plain C so it can be included from
 * Cython-generated C and from C++. */

#include <limits.h>
#include <math.h>

/* Return the number of events until the next sampled one when every event is sampled
 * independently with probability 1 / mean.
 *
 * The gap is geometric on {1, 2, ...} with expectation mean, drawn by inverse transform:
 * 1 + floor(log(uniform) / log(1 - 1 / mean)). Weighting each sample by mean therefore keeps
 * counts unbiased. log1p keeps the denominator accurate when mean is large.
 *
 * uniform must be in (0, 1]. Returns 0 when mean is NaN, infinite or not positive, 1 when
 * mean <= 1 (every event is sampled), and clamps the result to INT_MAX. */
static inline int
dd_geometric_sampling_gap(double mean, double uniform)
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
    gap = 1.0 + floor(log(uniform) / log1p(-1.0 / mean));
    /* Clamp before the cast: converting an out-of-range double to int is undefined. */
    return gap < (double)INT_MAX ? (int)gap : INT_MAX;
}

#endif /* DDTRACE_PROFILING_COLLECTOR_SAMPLING_GAP_H */
