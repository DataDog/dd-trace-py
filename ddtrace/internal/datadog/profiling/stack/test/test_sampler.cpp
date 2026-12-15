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
    return Datadog::Sample::borrow_profiler_stats()
      .value.get(Datadog::ProfilerStats::Gauge::sampling_interval_us)
      .value();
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
        // Start each case from a value no case expects, so a setter that ignored its input fails.
        ASSERT_EQ(effective_interval_after_set(0.0123), 12300u);
        EXPECT_EQ(effective_interval_after_set(c.interval_s), c.expected_us) << "set_interval(" << c.interval_s << ")";
    }
}

TEST(Sampler, SetMaxSamplingPeriodClampsToSamplingPeriodBounds)
{
    auto& sampler = Datadog::Sampler::get();
    const struct
    {
        unsigned int period_us;
        microsecond_t expected_us;
    } cases[] = {
        { 0, g_min_sampling_period_us },
        { std::numeric_limits<unsigned int>::max(), g_max_sampling_period_us },
        { 100'000, 100'000 },
    };
    for (const auto& c : cases) {
        // Start each case from a value no case expects, so a setter that ignored its input fails.
        sampler.set_max_sampling_period(12'300);
        ASSERT_EQ(sampler.max_sampling_period(), 12'300);
        sampler.set_max_sampling_period(c.period_us);
        EXPECT_EQ(sampler.max_sampling_period(), c.expected_us) << "set_max_sampling_period(" << c.period_us << ")";
    }
    sampler.set_max_sampling_period(g_max_sampling_period_us);
}
