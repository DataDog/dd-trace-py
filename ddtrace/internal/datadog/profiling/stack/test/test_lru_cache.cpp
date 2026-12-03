#include <echion/cache.h>

#include <gtest/gtest.h>

#include <memory>

namespace {

void
store(LRUCache<int, int>& cache, int key, int value)
{
    cache.store(key, std::make_unique<int>(value));
}

} // namespace

TEST(LRUCache, EvictsLeastRecentlyUsedEntry)
{
    LRUCache<int, int> cache(2);
    store(cache, 1, 10);
    store(cache, 2, 20);
    ASSERT_TRUE(cache.lookup(1));

    store(cache, 3, 30);

    EXPECT_FALSE(cache.lookup(2));
    auto first = cache.lookup(1);
    ASSERT_TRUE(first);
    EXPECT_EQ(first->get(), 10);
    auto third = cache.lookup(3);
    ASSERT_TRUE(third);
    EXPECT_EQ(third->get(), 30);
}

TEST(LRUCache, CapacityOneKeepsOnlyNewestEntry)
{
    LRUCache<int, int> cache(1);
    store(cache, 1, 10);
    store(cache, 2, 20);

    EXPECT_FALSE(cache.lookup(1));
    auto second = cache.lookup(2);
    ASSERT_TRUE(second);
    EXPECT_EQ(second->get(), 20);
}

TEST(LRUCache, StoreExistingKeyReplacesValueWithoutTakingASecondSlot)
{
    LRUCache<int, int> cache(2);
    store(cache, 1, 10);
    store(cache, 1, 11);

    // A leftover node for key 1 would be evicted here and take key 1's index entry with it.
    store(cache, 2, 20);

    auto first = cache.lookup(1);
    ASSERT_TRUE(first);
    EXPECT_EQ(first->get(), 11);
    EXPECT_TRUE(cache.lookup(2));
}
