#include "echion/echion_sampler.h"
#include "echion/greenlets.h"
#include "echion/task_name.h"
#include "echion/threads.h"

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

void*
operator new(std::size_t size)
{
    if (t_count_allocations) {
        g_allocations.fetch_add(1, std::memory_order_relaxed);
    }
    if (void* ptr = std::malloc(size == 0 ? 1 : size)) {
        return ptr;
    }
    throw std::bad_alloc();
}

void
operator delete(void* ptr) noexcept
{
    std::free(ptr);
}

void
operator delete(void* ptr, std::size_t) noexcept
{
    std::free(ptr);
}

namespace {

constexpr unsigned long NATIVE_ID = 4242;
constexpr GreenletInfo::ID ON_CPU_LEAF_ID = 5000;
constexpr GreenletInfo::ID FIRST_LEAF_ID = 10000;

// Zero-filled memory read as a suspended greenlet's frame: unwinding it yields no Python frames.
alignas(64) unsigned char empty_frame_storage[8192] = {};
PyObject* const EMPTY_FRAME = reinterpret_cast<PyObject*>(empty_frame_storage);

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
        track(echion, id, EMPTY_FRAME);
        if (id < depth) {
            link(echion, id + 1, id);
        }
    }
    for (GreenletInfo::ID id = FIRST_LEAF_ID; id < FIRST_LEAF_ID + n_leaves; id++) {
        track(echion, id, EMPTY_FRAME);
        link(echion, 1, id);
    }
}

size_t
count_unwind_allocations(size_t n_leaves)
{
    EchionSampler echion;
#if defined PL_LINUX
    ThreadInfo thread(1, NATIVE_ID, "test-thread", CLOCK_THREAD_CPUTIME_ID);
#elif defined PL_DARWIN
    ThreadInfo thread(1, NATIVE_ID, "test-thread", mach_thread_self());
#endif
    track_leaves_with_shared_chain(echion, n_leaves, 64);

    const size_t before = g_allocations.load();
    t_count_allocations = true;
    auto result = thread.unwind(echion, PyThreadState_Get(), 1000);
    t_count_allocations = false;
    EXPECT_TRUE(result);
    const size_t allocations = g_allocations.load() - before;

    EXPECT_EQ(thread.current_greenlets.size(), echion.max_tasks_per_sample());
    return allocations;
}

} // namespace

TEST(GreenletSnapshot, UnwindWorkDoesNotGrowWithLeavesBeyondCap)
{
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());

    // Parent chains and names are copied under greenlet_info_map_lock, which every greenlet switch takes. Only the
    // leaves selected for the sample should pay for that.
    const size_t few_leaves = count_unwind_allocations(500);
    const size_t many_leaves = count_unwind_allocations(5000);
    EXPECT_LT(many_leaves, 2 * few_leaves) << "500 leaves: " << few_leaves << ", 5000 leaves: " << many_leaves;
}

TEST(GreenletSnapshot, SelectsOnCpuLeafFirstAndCopiesFullParentChains)
{
    constexpr size_t n_leaves = 1000;
    constexpr size_t depth = 100;
    EchionSampler echion;
    track_leaves_with_shared_chain(echion, n_leaves, depth);
    track(echion, ON_CPU_LEAF_ID, Py_None);
    link(echion, 1, ON_CPU_LEAF_ID);

    auto snapshots = snapshot_greenlets(echion, NATIVE_ID);

    EXPECT_EQ(snapshots.n_leaves, n_leaves + 1);
    ASSERT_EQ(snapshots.selected.size(), echion.max_tasks_per_sample());
    EXPECT_EQ(snapshots.selected[0].greenlet_id, ON_CPU_LEAF_ID);
    EXPECT_EQ(snapshots.selected[0].frame, Py_None);

    std::set<GreenletInfo::ID> selected_ids;
    for (const auto& snap : snapshots.selected) {
        EXPECT_TRUE(selected_ids.insert(snap.greenlet_id).second);
        EXPECT_TRUE(snap.greenlet_id == ON_CPU_LEAF_ID ||
                    (snap.greenlet_id >= FIRST_LEAF_ID && snap.greenlet_id < FIRST_LEAF_ID + n_leaves));
        EXPECT_EQ(name_of(snap.name), literal_name(snap.greenlet_id));
        ASSERT_EQ(snap.parent_chain.size(), depth);
        for (size_t i = 0; i < depth; i++) {
            EXPECT_EQ(name_of(snap.parent_chain[i].first), literal_name(i + 1));
            EXPECT_EQ(snap.parent_chain[i].second, EMPTY_FRAME);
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
    // The running leaf comes first.
    track(echion, 50, Py_None);

    auto snapshots = snapshot_greenlets(echion, NATIVE_ID);

    EXPECT_EQ(snapshots.n_leaves, 4);
    ASSERT_EQ(snapshots.selected.size(), 4);
    EXPECT_EQ(snapshots.selected[0].greenlet_id, 50);

    std::map<GreenletInfo::ID, std::vector<std::pair<std::string, PyObject*>>> chains;
    for (const auto& snap : snapshots.selected) {
        auto& chain = chains[snap.greenlet_id];
        for (const auto& [name, frame] : snap.parent_chain) {
            chain.emplace_back(name_of(name), frame);
        }
    }
    using Chain = std::vector<std::pair<std::string, PyObject*>>;
    EXPECT_EQ(chains.size(), 4);
    EXPECT_EQ(chains[10], (Chain{ { literal_name(11), &frames[1] } }));
    EXPECT_EQ(chains[20], Chain{});
    EXPECT_EQ(chains[30], Chain{});
    EXPECT_EQ(chains[50], Chain{});
}

TEST(GreenletSnapshot, SnapshotIsEmptyForThreadWithoutGreenlets)
{
    EchionSampler echion;
    track(echion, 10, Py_None);

    auto snapshots = snapshot_greenlets(echion, NATIVE_ID);

    EXPECT_EQ(snapshots.n_leaves, 0);
    EXPECT_TRUE(snapshots.selected.empty());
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
