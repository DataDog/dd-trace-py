#include "echion/echion_sampler.h"

#include <gtest/gtest.h>

#include <sys/mman.h>
#include <unistd.h>

#include <cstdint>
#include <mutex>
#include <stdexcept>
#include <unordered_set>
#include <vector>

namespace {

PyObject*
fake_child(size_t i)
{
    // Only used as map keys, never read.
    return reinterpret_cast<PyObject*>(uintptr_t{ 0x100000 } + i * sizeof(void*));
}

PyObject*
as_child(FutureObj& future)
{
    return reinterpret_cast<PyObject*>(&future);
}

FutureObj
future_in_state(fut_state state)
{
    FutureObj future{};
    future.future_state = state;
    return future;
}

void
link_locked(EchionSampler& echion, PyObject* parent, PyObject* child)
{
    std::lock_guard<std::mutex> guard(echion.task_link_map_lock());
    echion.link_task(parent, child);
}

void
weak_link_locked(EchionSampler& echion, PyObject* parent, PyObject* child)
{
    std::lock_guard<std::mutex> guard(echion.task_link_map_lock());
    echion.weak_link_task(parent, child);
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
    constexpr size_t old_links = 3;
    constexpr size_t new_links = 2;
    constexpr size_t relinks = 1;

    for (size_t i = 0; i < old_links; i++) {
        link_locked(echion, &old_parent, fake_child(i));
        weak_link_locked(echion, &old_parent, fake_child(i));
    }

    echion.with_detached_task_links([&](TaskLinkMap& links, TaskLinkMap& weak_links) {
        EXPECT_EQ(links.size(), old_links);
        EXPECT_EQ(weak_links.size(), old_links);

        // Linking would deadlock if the lock were held.
        ASSERT_TRUE(echion.task_link_map_lock().try_lock()) << "task_link_map_lock is held while links are detached";
        echion.task_link_map_lock().unlock();
        for (size_t i = 0; i < relinks; i++) {
            link_locked(echion, &new_parent, fake_child(i));
            weak_link_locked(echion, &new_parent, fake_child(i));
        }
        for (size_t i = old_links; i < old_links + new_links; i++) {
            link_locked(echion, &new_parent, fake_child(i));
            weak_link_locked(echion, &new_parent, fake_child(i));
        }

        // The work on the detached maps is kept as well.
        links.erase(fake_child(old_links - 1));
    });

    const auto& links = echion.task_link_map();
    const auto& weak_links = echion.weak_task_link_map();
    EXPECT_EQ(links.size(), old_links + new_links - 1);
    EXPECT_EQ(weak_links.size(), old_links + new_links);
    for (size_t i = 0; i < old_links + new_links; i++) {
        PyObject* expected_parent = (i < relinks || i >= old_links) ? &new_parent : &old_parent;
        if (i != old_links - 1) {
            ASSERT_EQ(links.count(fake_child(i)), 1u) << i;
            EXPECT_EQ(links.at(fake_child(i)).parent, expected_parent) << i;
        }
        ASSERT_EQ(weak_links.count(fake_child(i)), 1u) << i;
        EXPECT_EQ(weak_links.at(fake_child(i)).parent, expected_parent) << i;
    }
}

TEST(TaskLinks, RelinkWhileDetachedGetsFullGracePeriod)
{
    EchionSampler echion;
    PyObject old_parent{};
    PyObject new_parent{};
    PyObject child{};

    echion.link_task(&old_parent, &child);
    echion.prune_task_links({});
    ASSERT_TRUE(echion.task_link_map().at(&child).missing_from_last_snapshot);

    echion.with_detached_task_links([&](TaskLinkMap&, TaskLinkMap&) { link_locked(echion, &new_parent, &child); });
    echion.prune_task_links({});
    ASSERT_EQ(echion.task_link_map().count(&child), 1u);
    EXPECT_EQ(echion.task_link_map().at(&child).parent, &new_parent);

    echion.prune_task_links({});
    EXPECT_EQ(echion.task_link_map().count(&child), 0u);
}

TEST(TaskLinks, LinksBeyondCapAreDroppedAndCounted)
{
    EchionSampler echion;
    PyObject parent{};
    PyObject new_parent{};
    constexpr size_t extra = 10;

    // Links are reattached when processing throws, and no longer count toward the cap as detached.
    echion.link_task(&parent, fake_child(0));
    EXPECT_THROW(echion.with_detached_task_links([](TaskLinkMap&, TaskLinkMap&) { throw std::runtime_error("x"); }),
                 std::runtime_error);
    ASSERT_EQ(echion.task_link_map().count(fake_child(0)), 1u) << "links are lost when processing throws";

    for (size_t i = 1; i < MAX_TASK_LINKS + extra; i++) {
        echion.link_task(&parent, fake_child(i));
    }
    EXPECT_EQ(echion.task_link_map().size(), MAX_TASK_LINKS);
    EXPECT_EQ(echion.task_link_cap_drops(), extra);

    // Relinking a child already in the full map replaces its link.
    echion.link_task(&new_parent, fake_child(0));
    EXPECT_EQ(echion.task_link_map().at(fake_child(0)).parent, &new_parent);
    EXPECT_EQ(echion.task_link_cap_drops(), extra);

    // Each map has its own cap.
    echion.weak_link_task(&parent, fake_child(0));
    EXPECT_EQ(echion.weak_task_link_map().size(), 1u);
    EXPECT_EQ(echion.task_link_cap_drops(), extra);

    PyObject* new_child = fake_child(MAX_TASK_LINKS + extra);
    echion.with_detached_task_links([&](TaskLinkMap&, TaskLinkMap&) {
        link_locked(echion, &parent, new_child);
        EXPECT_EQ(echion.task_link_cap_drops(), extra + 1) << "the cap does not count detached links";

        // A fork while the links are detached abandons them with the sampling thread, so the child process starts
        // with empty maps. The link maps are empty here, so resetting them abandons no memory.
        echion.reset_task_links_after_fork();
        EXPECT_EQ(echion.task_link_cap_drops(), 0u);
        link_locked(echion, &parent, new_child);
        EXPECT_EQ(echion.task_link_map().count(new_child), 1u)
          << "detached links still count toward the cap after fork";
        EXPECT_EQ(echion.task_link_cap_drops(), 0u);
    });
}

TEST(TaskLinks, SweepReadsStateOfAsyncioTasksAndFutures)
{
    // The Tasks of an event loop that is not tracked are in no Task snapshot, so prune_task_links never runs for them.
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    _set_pid(getpid());
    PyObject* globals = PyDict_New();
    ASSERT_NE(globals, nullptr);
    ASSERT_EQ(PyDict_SetItemString(globals, "__builtins__", PyEval_GetBuiltins()), 0);
    PyObject* result = PyRun_String(R"(
import asyncio
loop = asyncio.new_event_loop()
async def wait_forever():
    await asyncio.Event().wait()
async def finish():
    pass
pending_task = loop.create_task(wait_forever())
done_task = loop.create_task(finish())
loop.run_until_complete(done_task)
pending_future = loop.create_future()
done_future = loop.create_future()
done_future.set_result(None)
cancelled_future = loop.create_future()
cancelled_future.cancel()
)",
                                    Py_file_input,
                                    globals,
                                    globals);
    ASSERT_NE(result, nullptr);
    Py_DECREF(result);

    auto named_object = [&](const char* name) { return PyDict_GetItemString(globals, name); };
    EchionSampler echion;
    PyObject* parent = named_object("loop");
    echion.weak_link_task(parent, named_object("pending_task"));
    echion.weak_link_task(parent, named_object("done_task"));
    for (const char* name : { "pending_future", "done_future", "cancelled_future" }) {
        echion.link_task(parent, named_object(name));
    }

    // A child whose memory can no longer be read is done as well.
    const size_t page_size = static_cast<size_t>(sysconf(_SC_PAGESIZE));
    void* page = mmap(nullptr, page_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    ASSERT_NE(page, MAP_FAILED);
    ASSERT_EQ(munmap(page, page_size), 0);
    echion.weak_link_task(parent, static_cast<PyObject*>(page));

    echion.erase_done_task_links();
    EXPECT_EQ(echion.weak_task_link_map().count(static_cast<PyObject*>(page)), 0u) << "unreadable child is kept";
    EXPECT_EQ(echion.weak_task_link_map().size(), 1u);
    EXPECT_EQ(echion.weak_task_link_map().count(named_object("pending_task")), 1u);
    EXPECT_EQ(echion.task_link_map().size(), 1u);
    EXPECT_EQ(echion.task_link_map().count(named_object("pending_future")), 1u);

    result = PyRun_String(R"(
pending_task.cancel()
try:
    loop.run_until_complete(pending_task)
except asyncio.CancelledError:
    pass
loop.close()
)",
                          Py_file_input,
                          globals,
                          globals);
    EXPECT_NE(result, nullptr);
    Py_XDECREF(result);

    echion.erase_done_task_links();
    EXPECT_TRUE(echion.weak_task_link_map().empty());
    Py_DECREF(globals);
}

TEST(TaskLinks, SweepChecksBoundedNumberOfBucketsPerCycle)
{
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    constexpr size_t children = 10000;
    std::vector<FutureObj> finished(children, future_in_state(STATE_FINISHED));
    for (auto& child : finished) {
        echion.weak_link_task(&parent, as_child(child));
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
