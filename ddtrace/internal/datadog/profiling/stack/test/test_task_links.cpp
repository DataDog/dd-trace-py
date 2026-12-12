#include "dd_wrapper/include/profiler_stats.hpp"
#include "echion/echion_sampler.h"

#include <gtest/gtest.h>

#include <sys/mman.h>
#include <unistd.h>

#include <cstdint>
#include <unordered_set>
#include <vector>

namespace {

// Takes the asyncio task link cap drops counted since the last call. The count is process-wide, so a test calls this
// before its first link to drop the counts of earlier tests.
size_t
take_task_link_cap_drops()
{
    using Datadog::ProfilerStats;
    ProfilerStats stats;
    stats.collect_pending();
    return stats.get(ProfilerStats::Counter::asyncio_task_link_cap_drops);
}

} // namespace

TEST(TaskLinks, LinkSurvivesOneSnapshotWithoutChild)
{
    // The child was created and linked by gather after the snapshot was taken, so the snapshot does not have it yet.
    EchionSampler echion;
    PyObject parent{};
    PyObject child{};

    echion.link_task(&parent, &child);
    echion.prune_task_links({ &parent });
    ASSERT_EQ(echion.task_link_map().count(&child), 1u);
    EXPECT_EQ(echion.task_link_map()[&child].parent, &parent);

    echion.prune_task_links({ &parent, &child });
    echion.prune_task_links({ &parent });
    EXPECT_EQ(echion.task_link_map().count(&child), 1u);
}

TEST(TaskLinks, LinkIsRemovedAfterTwoSnapshotsWithoutChild)
{
    EchionSampler echion;
    PyObject parent{};
    PyObject child{};

    echion.link_task(&parent, &child);
    echion.prune_task_links({ &parent, &child });
    echion.prune_task_links({ &parent });
    echion.prune_task_links({ &parent });
    EXPECT_EQ(echion.task_link_map().count(&child), 0u);
}

TEST(TaskLinks, LinkOfChildNeverSeenIsRemoved)
{
    // A short-lived gather child ran and finished between two snapshots, so no snapshot ever had it. Its link must
    // not stay in the map forever: the sampler walks the whole map on every sample.
    EchionSampler echion;
    PyObject parent{};
    PyObject children[10]{};

    for (auto& child : children) {
        echion.link_task(&parent, &child);
    }
    echion.prune_task_links({ &parent });
    echion.prune_task_links({ &parent });
    EXPECT_TRUE(echion.task_link_map().empty());
}

TEST(TaskLinks, NewLinkForReusedAddressGetsFullGracePeriod)
{
    // A finished child was missing from one snapshot. A new Task at the same address is linked before the next
    // snapshot, which misses it as well.
    EchionSampler echion;
    PyObject old_parent{};
    PyObject new_parent{};
    PyObject child{};

    echion.link_task(&old_parent, &child);
    echion.prune_task_links({ &old_parent, &new_parent });
    echion.link_task(&new_parent, &child);
    echion.prune_task_links({ &old_parent, &new_parent });
    ASSERT_EQ(echion.task_link_map().count(&child), 1u);
    EXPECT_EQ(echion.task_link_map()[&child].parent, &new_parent);
}

TEST(TaskLinks, StrongAndWeakLinksArePrunedIndependently)
{
    // The same child can have both a gather link and a create_task link. Missing it from one snapshot must start the
    // grace period of both links, not let one consume the grace period of the other.
    EchionSampler echion;
    PyObject parent{};
    PyObject child{};

    echion.link_task(&parent, &child);
    echion.weak_link_task(&parent, &child);
    echion.prune_task_links({ &parent });
    EXPECT_EQ(echion.task_link_map().count(&child), 1u);
    EXPECT_EQ(echion.weak_task_link_map().count(&child), 1u);

    echion.prune_task_links({ &parent });
    EXPECT_EQ(echion.task_link_map().count(&child), 0u);
    EXPECT_EQ(echion.weak_task_link_map().count(&child), 0u);
}

TEST(TaskLinks, PruneReturnsParentsOfStrongLinks)
{
    EchionSampler echion;
    PyObject gather_parent{};
    PyObject creator{};
    PyObject gather_child{};
    PyObject created_child{};

    echion.link_task(&gather_parent, &gather_child);
    echion.weak_link_task(&creator, &created_child);
    const auto parents = echion.prune_task_links({ &gather_parent, &creator, &gather_child, &created_child });
    EXPECT_EQ(parents, std::unordered_set<PyObject*>{ &gather_parent });
}

TEST(TaskLinks, LinksMadeWhileDetachedAreMergedBack)
{
    // The event loop keeps linking while the sampling thread works on the detached maps.
    EchionSampler echion;
    PyObject old_parent{};
    PyObject new_parent{};
    PyObject child{};

    echion.link_task(&old_parent, &child);
    echion.prune_task_links({});
    echion.with_detached_task_links([&](TaskLinkMap&, TaskLinkMap&) {
        ASSERT_TRUE(echion.task_link_map_lock().try_lock()) << "task_link_map_lock is held while links are detached";
        echion.link_task(&new_parent, &child);
        echion.weak_link_task(&new_parent, &child);
        echion.task_link_map_lock().unlock();
    });

    // The new link replaces the detached one, with the full grace period.
    echion.prune_task_links({});
    ASSERT_EQ(echion.task_link_map().count(&child), 1u);
    EXPECT_EQ(echion.task_link_map().at(&child).parent, &new_parent);
    EXPECT_EQ(echion.weak_task_link_map().count(&child), 1u);

    // The links are attached again when processing throws.
    EXPECT_ANY_THROW(echion.with_detached_task_links([](TaskLinkMap&, TaskLinkMap&) { throw 0; }));
    EXPECT_EQ(echion.task_link_map().count(&child), 1u);
}

TEST(TaskLinks, LinksBeyondCapAreDroppedAndCounted)
{
    EchionSampler echion;
    PyObject parent{};
    PyObject new_parent{};
    constexpr size_t extra = 10;
    auto fake_child = [](size_t i) { return reinterpret_cast<PyObject*>(uintptr_t{ 0x100000 } + i * sizeof(void*)); };

    take_task_link_cap_drops();
    for (size_t i = 0; i < MAX_TASK_LINKS + extra; i++) {
        echion.link_task(&parent, fake_child(i));
    }
    EXPECT_EQ(echion.task_link_map().size(), MAX_TASK_LINKS);

    // Relinking a child in the full map replaces its link, and each map has its own cap.
    echion.link_task(&new_parent, fake_child(0));
    echion.weak_link_task(&parent, fake_child(0));
    EXPECT_EQ(echion.task_link_map().at(fake_child(0)).parent, &new_parent);
    EXPECT_EQ(echion.weak_task_link_map().size(), 1u);
    EXPECT_EQ(take_task_link_cap_drops(), extra);

    echion.with_detached_task_links([&](TaskLinkMap&, TaskLinkMap&) {
        echion.link_task(&parent, fake_child(MAX_TASK_LINKS + extra));
        EXPECT_EQ(take_task_link_cap_drops(), 1u) << "the cap does not count detached links";

        // A fork while the links are detached abandons them with the sampling thread, so the child has room again.
        echion.reset_task_links_after_fork();
        echion.link_task(&parent, fake_child(MAX_TASK_LINKS + extra));
        EXPECT_EQ(echion.task_link_map().count(fake_child(MAX_TASK_LINKS + extra)), 1u);
        EXPECT_EQ(take_task_link_cap_drops(), 0u);
    });
}

TEST(TaskLinks, SweepReadsStateOfAsyncioTasksAndFutures)
{
    // The Tasks of an event loop that is not tracked are in no Task snapshot, so prune_task_links never runs for them.
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());
    ASSERT_EQ(PyRun_SimpleString(R"(
import asyncio
loop = asyncio.new_event_loop()
async def noop():
    pass
done_task = loop.create_task(noop())
loop.run_until_complete(done_task)
pending_task = loop.create_task(noop())
cancelled_future = loop.create_future()
cancelled_future.cancel()
pending_future = loop.create_future()
)"),
              0);
    PyObject* globals = PyModule_GetDict(PyImport_AddModule("__main__"));
    auto named = [&](const char* name) { return PyDict_GetItemString(globals, name); };

    EchionSampler echion;
    echion.weak_link_task(named("loop"), named("done_task"));
    echion.weak_link_task(named("loop"), named("pending_task"));
    echion.link_task(named("loop"), named("cancelled_future"));
    echion.link_task(named("loop"), named("pending_future"));

    // A child whose memory can no longer be read is done as well.
    const size_t page_size = static_cast<size_t>(sysconf(_SC_PAGESIZE));
    void* page = mmap(nullptr, page_size, PROT_READ, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    ASSERT_EQ(munmap(page, page_size), 0);
    echion.weak_link_task(named("loop"), static_cast<PyObject*>(page));
    echion.erase_done_task_links();
    EXPECT_EQ(echion.weak_task_link_map().size(), 1u);
    EXPECT_EQ(echion.weak_task_link_map().count(named("pending_task")), 1u);
    EXPECT_EQ(echion.task_link_map().size(), 1u);
    EXPECT_EQ(echion.task_link_map().count(named("pending_future")), 1u);
    EXPECT_EQ(PyRun_SimpleString("loop.run_until_complete(pending_task)\nloop.close()"), 0);
}

TEST(TaskLinks, SweepChecksBoundedNumberOfBucketsPerCycle)
{
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    constexpr size_t children = 10000;
    std::vector<FutureObj> finished(children);
    for (auto& child : finished) {
        child.future_state = STATE_FINISHED;
        echion.weak_link_task(&parent, reinterpret_cast<PyObject*>(&child));
    }
    const size_t bucket_count = echion.weak_task_link_map().bucket_count();
    ASSERT_GT(bucket_count, 4 * TASK_LINK_SWEEP_BUCKETS_PER_CYCLE);

    echion.erase_done_task_links();
    const size_t removed = children - echion.weak_task_link_map().size();
    EXPECT_GT(removed, 0u);
    EXPECT_LT(removed, children / 4);

    // The cursor goes round the whole map.
    const size_t cycles_per_round =
      (bucket_count + TASK_LINK_SWEEP_BUCKETS_PER_CYCLE - 1) / TASK_LINK_SWEEP_BUCKETS_PER_CYCLE;
    for (size_t i = 1; i < cycles_per_round; i++) {
        echion.erase_done_task_links();
    }
    EXPECT_TRUE(echion.weak_task_link_map().empty());
}
