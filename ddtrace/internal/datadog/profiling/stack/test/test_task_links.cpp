#include "echion/echion_sampler.h"

#include <gtest/gtest.h>

#include <sys/mman.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <thread>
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
    constexpr size_t old_links = 1000;
    constexpr size_t new_links = 100;
    constexpr size_t relinks = 10;

    for (size_t i = 0; i < old_links; i++) {
        link_locked(echion, &old_parent, fake_child(i));
        weak_link_locked(echion, &old_parent, fake_child(i));
    }

    echion.with_detached_task_links([&](TaskLinkMap& links, TaskLinkMap& weak_links) {
        EXPECT_EQ(links.size(), old_links);
        EXPECT_EQ(weak_links.size(), old_links);

        std::thread event_loop([&] {
            for (size_t i = 0; i < relinks; i++) {
                link_locked(echion, &new_parent, fake_child(i));
                weak_link_locked(echion, &new_parent, fake_child(i));
            }
            for (size_t i = old_links; i < old_links + new_links; i++) {
                link_locked(echion, &new_parent, fake_child(i));
                weak_link_locked(echion, &new_parent, fake_child(i));
            }
        });
        event_loop.join();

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

TEST(TaskLinks, LockIsFreeWhileLinksAreDetached)
{
    EchionSampler echion;
    PyObject parent{};
    for (size_t i = 0; i < 1000; i++) {
        link_locked(echion, &parent, fake_child(i));
    }

    bool lock_was_free = false;
    echion.with_detached_task_links([&](TaskLinkMap&, TaskLinkMap&) {
        lock_was_free = echion.task_link_map_lock().try_lock();
        if (lock_was_free) {
            echion.task_link_map_lock().unlock();
        }
    });
    EXPECT_TRUE(lock_was_free);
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

TEST(TaskLinks, LinksAreReattachedWhenProcessingThrows)
{
    EchionSampler echion;
    PyObject parent{};
    PyObject child{};
    echion.link_task(&parent, &child);

    EXPECT_THROW(echion.with_detached_task_links([](TaskLinkMap&, TaskLinkMap&) { throw std::runtime_error("x"); }),
                 std::runtime_error);
    EXPECT_EQ(echion.task_link_map().count(&child), 1u);

    // The cap no longer counts the links as detached.
    for (size_t i = 0; i < MAX_TASK_LINKS - 1; i++) {
        echion.link_task(&parent, fake_child(i));
    }
    EXPECT_EQ(echion.task_link_map().size(), MAX_TASK_LINKS);
    EXPECT_EQ(echion.task_link_cap_drops(), 0u);
}

TEST(TaskLinks, LinksBeyondCapAreDroppedAndCounted)
{
    EchionSampler echion;
    PyObject parent{};
    PyObject new_parent{};
    constexpr size_t extra = 10;

    for (size_t i = 0; i < MAX_TASK_LINKS + extra; i++) {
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
}

TEST(TaskLinks, CapCoversDetachedLinks)
{
    EchionSampler echion;
    PyObject parent{};
    for (size_t i = 0; i < MAX_TASK_LINKS; i++) {
        echion.link_task(&parent, fake_child(i));
    }

    echion.with_detached_task_links(
      [&](TaskLinkMap&, TaskLinkMap&) { link_locked(echion, &parent, fake_child(MAX_TASK_LINKS)); });
    EXPECT_EQ(echion.task_link_map().size(), MAX_TASK_LINKS);
    EXPECT_EQ(echion.task_link_cap_drops(), 1u);
}

TEST(TaskLinks, SweepRemovesLinksOfDoneChildrenWithoutSnapshot)
{
    // The Tasks of an event loop that is not tracked are in no Task snapshot, so prune_task_links never runs for them.
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    FutureObj pending = future_in_state(STATE_PENDING);
    FutureObj finished = future_in_state(STATE_FINISHED);
    FutureObj cancelled = future_in_state(STATE_CANCELLED);

    for (FutureObj* child : { &pending, &finished, &cancelled }) {
        echion.link_task(&parent, as_child(*child));
        echion.weak_link_task(&parent, as_child(*child));
    }

    echion.erase_done_task_links();
    for (const TaskLinkMap* links : { &echion.task_link_map(), &echion.weak_task_link_map() }) {
        EXPECT_EQ(links->size(), 1u);
        EXPECT_EQ(links->count(as_child(pending)), 1u);
    }

    pending.future_state = STATE_FINISHED;
    echion.erase_done_task_links();
    EXPECT_TRUE(echion.task_link_map().empty());
    EXPECT_TRUE(echion.weak_task_link_map().empty());
}

TEST(TaskLinks, SweepReadsStateOfAsyncioTasksAndFutures)
{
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

    echion.erase_done_task_links();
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

TEST(TaskLinks, SweepRemovesLinkOfUnmappedChild)
{
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};

    const size_t page_size = static_cast<size_t>(sysconf(_SC_PAGESIZE));
    void* page = mmap(nullptr, page_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    ASSERT_NE(page, MAP_FAILED);
    ASSERT_EQ(munmap(page, page_size), 0);

    echion.weak_link_task(&parent, static_cast<PyObject*>(page));
    echion.erase_done_task_links();
    EXPECT_TRUE(echion.weak_task_link_map().empty());
}

TEST(TaskLinks, SweepKeepsChildAtReusedAddressOnlyWhilePending)
{
    // A child was freed without a snapshot pruning its link, and a pending Future now lives at its address.
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    auto memory = std::make_unique<FutureObj>(future_in_state(STATE_FINISHED));

    echion.weak_link_task(&parent, as_child(*memory));
    *memory = future_in_state(STATE_PENDING);
    echion.erase_done_task_links();
    EXPECT_EQ(echion.weak_task_link_map().count(as_child(*memory)), 1u);

    memory->future_state = STATE_FINISHED;
    echion.erase_done_task_links();
    EXPECT_TRUE(echion.weak_task_link_map().empty());
}

TEST(TaskLinks, SweepChecksBoundedNumberOfBucketsPerCycle)
{
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    constexpr size_t children = 50000;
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

TEST(TaskLinks, SweepKeepsMapsBoundedWithShortLivedChildren)
{
    // Children finish soon after they are linked, as with many short-lived Tasks, and no snapshot prunes their links.
    _set_pid(getpid());
    EchionSampler echion;
    PyObject parent{};
    constexpr size_t batch = 256;
    constexpr size_t batches = 300;
    // More children than the cap, so that the cap would be reached if no link were removed.
    static_assert(batch * batches > MAX_TASK_LINKS);
    std::vector<FutureObj> children(batch * batches, future_in_state(STATE_PENDING));
    size_t max_size = 0;
    for (size_t round = 0; round < batches; round++) {
        for (size_t i = round * batch; i < (round + 1) * batch; i++) {
            echion.weak_link_task(&parent, as_child(children[i]));
        }
        for (size_t i = round * batch; i < (round + 1) * batch; i++) {
            children[i].future_state = STATE_FINISHED;
        }
        max_size = std::max(max_size, echion.weak_task_link_map().size());
        echion.erase_done_task_links();
    }
    EXPECT_LE(max_size, batch);
    EXPECT_TRUE(echion.weak_task_link_map().empty());
    EXPECT_EQ(echion.task_link_cap_drops(), 0u);
}

TEST(TaskLinks, LinkingDoesNotWaitForPruning)
{
    // Pruning walks every link. The event loop links on every Task it creates, so it must not wait for that walk.
    EchionSampler echion;
    PyObject parent{};
    constexpr size_t links = 60000;
    std::unordered_set<PyObject*> live;
    for (size_t i = 0; i < links; i++) {
        echion.link_task(&parent, fake_child(i));
        echion.weak_link_task(&parent, fake_child(i));
        live.insert(fake_child(i));
    }

    using clock = std::chrono::steady_clock;
    struct Wait
    {
        clock::time_point start;
        clock::duration duration;
    };
    std::vector<Wait> waits;
    std::atomic<bool> stop{ false };
    std::thread event_loop([&] {
        for (size_t i = links; !stop.load(); i++) {
            const auto start = clock::now();
            {
                std::lock_guard<std::mutex> guard(echion.task_link_map_lock());
                echion.weak_link_task(&parent, fake_child(i));
            }
            waits.push_back({ start, clock::now() - start });
            std::this_thread::sleep_for(std::chrono::microseconds(50));
        }
    });

    struct Round
    {
        clock::time_point start;
        clock::time_point end;
    };
    std::vector<Round> rounds;
    for (int i = 0; i < 5; i++) {
        const auto start = clock::now();
        (void)echion.prune_task_links(live);
        rounds.push_back({ start, clock::now() });
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    stop.store(true);
    event_loop.join();

    // Take the round with the shortest longest wait, so that a preempted thread does not fail the test.
    auto shortest_round = clock::duration::max();
    auto shortest_longest_wait = clock::duration::max();
    for (const auto& round : rounds) {
        auto longest_wait = clock::duration::zero();
        bool linked_during_round = false;
        for (const auto& wait : waits) {
            if (wait.start >= round.start && wait.start < round.end) {
                linked_during_round = true;
                longest_wait = std::max(longest_wait, wait.duration);
            }
        }
        if (linked_during_round) {
            shortest_longest_wait = std::min(shortest_longest_wait, longest_wait);
        }
        shortest_round = std::min(shortest_round, round.end - round.start);
    }
    ASSERT_NE(shortest_longest_wait, clock::duration::max()) << "The event loop never linked while pruning";
    EXPECT_LT(shortest_longest_wait * 4, shortest_round)
      << "longest wait " << std::chrono::duration_cast<std::chrono::microseconds>(shortest_longest_wait).count()
      << "us, prune " << std::chrono::duration_cast<std::chrono::microseconds>(shortest_round).count() << "us";
}
