#include "sampler.hpp"

#include "dd_wrapper/include/sample.hpp"

#include <gtest/gtest.h>

#include <cmath>
#include <limits>

namespace {

size_t
effective_interval_after_set(double interval_s)
{
    Datadog::Sampler::get().set_interval(interval_s);
    return Datadog::Sample::profile_borrow().stats().get(Datadog::ProfilerStats::Gauge::sampling_interval_us).value();
}

} // namespace

TEST(Sampler, SetIntervalClampsAndReplacesNonFinite)
{
    constexpr double inf = std::numeric_limits<double>::infinity();
    const struct
    {
        double interval_s;
        size_t expected_us;
    } cases[] = {
        { 0.0, g_min_sampling_period_us },
        { -1.0, g_min_sampling_period_us },
        { 1e30, g_max_sampling_period_us },
        { 0.005, 5000 },
        { std::nan(""), g_default_sampling_period_us },
        { inf, g_default_sampling_period_us },
        // Last, so the singleton is left at the default interval.
        { -inf, g_default_sampling_period_us },
    };
    for (const auto& c : cases) {
        EXPECT_EQ(effective_interval_after_set(c.interval_s), c.expected_us) << "set_interval(" << c.interval_s << ")";
    }
}

TEST(Sampler, SetMaxSamplingPeriodClampsToSamplingPeriodBounds)
{
    auto& sampler = Datadog::Sampler::get();
    sampler.set_max_sampling_period(0);
    EXPECT_EQ(sampler.max_sampling_period(), static_cast<microsecond_t>(g_min_sampling_period_us));
    sampler.set_max_sampling_period(std::numeric_limits<unsigned int>::max());
    EXPECT_EQ(sampler.max_sampling_period(), static_cast<microsecond_t>(g_max_sampling_period_us));
    sampler.set_max_sampling_period(100'000);
    EXPECT_EQ(sampler.max_sampling_period(), 100'000);
    sampler.set_max_sampling_period(g_max_sampling_period_us);
}
