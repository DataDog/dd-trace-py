#include "echion/echion_sampler.h"
#include "echion/greenlets.h"
#include "echion/task_name.h"

#include <gtest/gtest.h>

#include <atomic>
#include <cstddef>
#include <cstdlib>
#include <map>
#include <memory>
#include <new>
#include <set>
#include <string>
#include <string_view>
#include <vector>

// Counts the allocations made by the calling thread while t_count_allocations is set, to measure the work done for
// a sample without timing it.
namespace {
std::atomic<size_t> g_allocations{ 0 };
thread_local bool t_count_allocations = false;
} // namespace

// Every non-aligned form is replaced so that the sanitizer runtimes never see a block allocated by their operator new
// being released by this file's operator delete (or the reverse). Valgrind intercepts these operators even when the
// executable defines them, so nothing is replaced and no allocations are counted there.
#if !defined(DD_VALGRIND)
namespace {
void*
counted_malloc(std::size_t size) noexcept
{
    if (t_count_allocations) {
        g_allocations.fetch_add(1, std::memory_order_relaxed);
    }
    return std::malloc(size == 0 ? 1 : size);
}

void*
counted_malloc_or_throw(std::size_t size)
{
    if (void* ptr = counted_malloc(size)) {
        return ptr;
    }
    throw std::bad_alloc();
}
} // namespace

void*
operator new(std::size_t size)
{
    return counted_malloc_or_throw(size);
}

void*
operator new[](std::size_t size)
{
    return counted_malloc_or_throw(size);
}

void*
operator new(std::size_t size, const std::nothrow_t&) noexcept
{
    return counted_malloc(size);
}

void*
operator new[](std::size_t size, const std::nothrow_t&) noexcept
{
    return counted_malloc(size);
}

void
operator delete(void* ptr) noexcept
{
    std::free(ptr);
}

void
operator delete[](void* ptr) noexcept
{
    std::free(ptr);
}

void
operator delete(void* ptr, std::size_t) noexcept
{
    std::free(ptr);
}

void
operator delete[](void* ptr, std::size_t) noexcept
{
    std::free(ptr);
}

void
operator delete(void* ptr, const std::nothrow_t&) noexcept
{
    std::free(ptr);
}

void
operator delete[](void* ptr, const std::nothrow_t&) noexcept
{
    std::free(ptr);
}
#endif

namespace {

constexpr unsigned long NATIVE_ID = 4242;
constexpr unsigned long OTHER_NATIVE_ID = 4343;
constexpr GreenletInfo::ID ON_CPU_LEAF_ID = 5000;
constexpr GreenletInfo::ID FIRST_LEAF_ID = 10000;

// Stands in for a suspended greenlet's frame; snapshot_greenlets only compares frame pointers.
PyObject suspended_frame{};

std::string
name_of(const TaskName& name)
{
    std::string result;
    name.visit_string([&](std::string_view value) { result = value; });
    return result;
}

std::string
literal_name(GreenletInfo::ID id)
{
    // Longer than the small-string buffer, so every copy of the name allocates.
    return "greenlet-with-a-long-name-" + std::to_string(id);
}

void
track(EchionSampler& echion, GreenletInfo::ID id, PyObject* frame)
{
    echion.greenlet_info_map().emplace(
      id, std::make_unique<GreenletInfo>(id, frame, TaskName::from_literal(literal_name(id))));
}

void
link(EchionSampler& echion, GreenletInfo::ID parent, GreenletInfo::ID child)
{
    echion.greenlet_parent_map()[child] = parent;
}

// Greenlets 1..depth form a chain (1's parent is 2, and so on), and every leaf is linked to greenlet 1.
void
track_leaves_with_shared_chain(EchionSampler& echion, size_t n_leaves, size_t depth)
{
    echion.greenlet_thread_map()[NATIVE_ID] = 1;
    for (GreenletInfo::ID id = 1; id <= depth; id++) {
        track(echion, id, &suspended_frame);
        if (id < depth) {
            link(echion, id + 1, id);
        }
    }
    for (GreenletInfo::ID id = FIRST_LEAF_ID; id < FIRST_LEAF_ID + n_leaves; id++) {
        track(echion, id, &suspended_frame);
        link(echion, 1, id);
    }
}

} // namespace

TEST(GreenletSnapshot, CappedSnapshotCopiesOnlySelectedLeaves)
{
    constexpr size_t max_tasks = 50;
    constexpr size_t depth = 8;

    // Names and parent chains are copied under greenlet_info_map_lock, which every greenlet switch takes. Only the
    // leaves selected for the sample should pay for that.
    auto counted_snapshot = [&](size_t n_off_cpu_leaves, GreenletSnapshots& snapshots) {
        EchionSampler echion;
        echion.set_max_tasks_per_sample(max_tasks);
        track_leaves_with_shared_chain(echion, n_off_cpu_leaves, depth);
        track(echion, ON_CPU_LEAF_ID, Py_None);
        link(echion, 1, ON_CPU_LEAF_ID);

        const size_t before = g_allocations.load();
        t_count_allocations = true;
        snapshots = snapshot_greenlets(echion, NATIVE_ID);
        t_count_allocations = false;
        return g_allocations.load() - before;
    };

    constexpr size_t n_leaves = 1000;
    GreenletSnapshots snapshots;
#if !defined(DD_VALGRIND)
    const size_t few_leaves = counted_snapshot(n_leaves / 10, snapshots);
    const size_t many_leaves = counted_snapshot(n_leaves, snapshots);
    EXPECT_LT(many_leaves, 2 * few_leaves)
      << n_leaves / 10 << " leaves: " << few_leaves << ", " << n_leaves << " leaves: " << many_leaves;
#else
    counted_snapshot(n_leaves, snapshots);
#endif

    EXPECT_EQ(snapshots.n_leaves, n_leaves + 1);
    ASSERT_EQ(snapshots.selected.size(), max_tasks);
    EXPECT_EQ(snapshots.selected[0].greenlet_id, ON_CPU_LEAF_ID);
    EXPECT_EQ(snapshots.selected[0].frame, Py_None);

    std::set<GreenletInfo::ID> selected_ids;
    for (const auto& snap : snapshots.selected) {
        EXPECT_TRUE(selected_ids.insert(snap.greenlet_id).second) << "duplicate leaf " << snap.greenlet_id;
        EXPECT_TRUE(snap.greenlet_id == ON_CPU_LEAF_ID ||
                    (snap.greenlet_id >= FIRST_LEAF_ID && snap.greenlet_id < FIRST_LEAF_ID + n_leaves))
          << "unexpected leaf " << snap.greenlet_id;
        EXPECT_EQ(name_of(snap.name), literal_name(snap.greenlet_id));
        ASSERT_EQ(snap.parent_chain.size(), depth) << "leaf " << snap.greenlet_id;
        for (size_t i = 0; i < depth; i++) {
            EXPECT_EQ(name_of(snap.parent_chain[i].first), literal_name(i + 1));
            EXPECT_EQ(snap.parent_chain[i].second, &suspended_frame);
        }
    }
}

TEST(GreenletSnapshot, UncappedSnapshotKeepsEveryLeafAndStopsChainsAtUnwindableParents)
{
    PyObject frames[8]{};
    EchionSampler echion;
    echion.set_max_tasks_per_sample(0);
    echion.greenlet_thread_map()[NATIVE_ID] = 1;

    // 10 -> 11 -> 12 (not started) -> 13: the chain stops before the parent without a frame.
    track(echion, 10, &frames[0]);
    track(echion, 11, &frames[1]);
    track(echion, 12, FRAME_NOT_SET);
    track(echion, 13, &frames[2]);
    link(echion, 11, 10);
    link(echion, 12, 11);
    link(echion, 13, 12);
    // 20 -> 21 (running): the chain stops before the running parent.
    track(echion, 20, &frames[3]);
    track(echion, 21, Py_None);
    link(echion, 21, 20);
    // 30 -> 31 (not tracked).
    track(echion, 30, &frames[4]);
    link(echion, 31, 30);
    // A leaf that has not been started is not sampled.
    track(echion, 40, FRAME_NOT_SET);
    // A running leaf comes first; only one of the two is treated as on-CPU, and the other is still kept.
    track(echion, 50, Py_None);
    track(echion, 51, Py_None);

    auto snapshots = snapshot_greenlets(echion, NATIVE_ID);

    EXPECT_EQ(snapshots.n_leaves, 5);
    ASSERT_EQ(snapshots.selected.size(), 5);
    EXPECT_EQ(snapshots.selected[0].frame, Py_None);

    std::map<GreenletInfo::ID, std::vector<std::pair<std::string, PyObject*>>> chains;
    for (const auto& snap : snapshots.selected) {
        auto& chain = chains[snap.greenlet_id];
        for (const auto& [name, frame] : snap.parent_chain) {
            chain.emplace_back(name_of(name), frame);
        }
    }
    using Chain = std::vector<std::pair<std::string, PyObject*>>;
    EXPECT_EQ(chains.size(), 5);
    EXPECT_EQ(chains[10], (Chain{ { literal_name(11), &frames[1] } }));
    EXPECT_EQ(chains[20], Chain{});
    EXPECT_EQ(chains[30], Chain{});
    EXPECT_EQ(chains[50], Chain{});
    EXPECT_EQ(chains[51], Chain{});

    auto other_thread_snapshots = snapshot_greenlets(echion, OTHER_NATIVE_ID);
    EXPECT_EQ(other_thread_snapshots.n_leaves, 0) << "thread without greenlets";
    EXPECT_TRUE(other_thread_snapshots.selected.empty()) << "thread without greenlets";
}

TEST(GreenletSnapshot, ReservoirSelectsOffCpuLeavesUniformly)
{
    constexpr size_t n_off_cpu_leaves = 10;
    constexpr size_t max_tasks = 3;
    constexpr int rounds = 9000;

    for (bool with_on_cpu_leaf : { true, false }) {
        SCOPED_TRACE(with_on_cpu_leaf ? "with on-CPU leaf" : "without on-CPU leaf");
        EchionSampler echion;
        echion.set_max_tasks_per_sample(max_tasks);
        echion.rng().seed(12345);
        track_leaves_with_shared_chain(echion, n_off_cpu_leaves, 0);
        if (with_on_cpu_leaf) {
            track(echion, ON_CPU_LEAF_ID, Py_None);
        }

        std::map<GreenletInfo::ID, int> selections;
        for (int round = 0; round < rounds; round++) {
            auto snapshots = snapshot_greenlets(echion, NATIVE_ID);
            ASSERT_EQ(snapshots.selected.size(), max_tasks);
            EXPECT_EQ(snapshots.n_leaves, n_off_cpu_leaves + (with_on_cpu_leaf ? 1 : 0));
            std::set<GreenletInfo::ID> ids;
            for (const auto& snap : snapshots.selected) {
                EXPECT_TRUE(ids.insert(snap.greenlet_id).second);
                selections[snap.greenlet_id]++;
            }
            if (with_on_cpu_leaf) {
                ASSERT_EQ(snapshots.selected[0].greenlet_id, ON_CPU_LEAF_ID);
            }
        }

        const size_t off_cpu_slots = with_on_cpu_leaf ? max_tasks - 1 : max_tasks;
        const double expected = static_cast<double>(rounds) * off_cpu_slots / n_off_cpu_leaves;
        for (GreenletInfo::ID id = FIRST_LEAF_ID; id < FIRST_LEAF_ID + n_off_cpu_leaves; id++) {
            EXPECT_NEAR(selections[id], expected, expected * 0.15) << "leaf " << id;
        }
    }
}
