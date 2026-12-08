#include <echion/cache.h>

#include <gtest/gtest.h>

#include <memory>

TEST(LRUCache, GetOrInsertReturnsTheCachedEntry)
{
    LRUCache<int, int> cache(2);
    auto first = std::make_unique<int>(10);
    int* first_raw = first.get();
    EXPECT_EQ(&cache.get_or_insert(1, std::move(first)), first_raw);
    (void)cache.get_or_insert(2, std::make_unique<int>(20));

    // An existing key returns the cached entry and discards the new value.
    auto second = std::make_unique<int>(11);
    int* second_raw = second.get();
    int& returned = cache.get_or_insert(1, std::move(second));
    EXPECT_NE(&returned, second_raw);
    EXPECT_EQ(&returned, first_raw);
    EXPECT_EQ(returned, 10);

    // It took no second slot and is now the most recently used entry, so key 2 is evicted next.
    (void)cache.get_or_insert(3, std::make_unique<int>(30));
    EXPECT_TRUE(cache.lookup(1));
    EXPECT_FALSE(cache.lookup(2));
    EXPECT_TRUE(cache.lookup(3));
}

TEST(LRUCache, EvictsLeastRecentlyUsedEntry)
{
    LRUCache<int, int> cache(2);
    (void)cache.get_or_insert(1, std::make_unique<int>(10));
    (void)cache.get_or_insert(2, std::make_unique<int>(20));
    // Using key 1 makes key 2 the least recently used entry.
    ASSERT_TRUE(cache.lookup(1));

    (void)cache.get_or_insert(3, std::make_unique<int>(30));

    EXPECT_FALSE(cache.lookup(2));
    EXPECT_TRUE(cache.lookup(1));
    EXPECT_TRUE(cache.lookup(3));
}

TEST(LRUCache, InsertAtCapacityKeepsTheInsertedEntry)
{
    LRUCache<int, int> cache(1);
    (void)cache.get_or_insert(1, std::make_unique<int>(10));
    auto value = std::make_unique<int>(20);
    int* raw = value.get();

    EXPECT_EQ(&cache.get_or_insert(2, std::move(value)), raw);

    EXPECT_FALSE(cache.lookup(1));
    auto hit = cache.lookup(2);
    ASSERT_TRUE(hit);
    EXPECT_EQ(&hit->get(), raw);
}

TEST(LRUCache, CapacityZeroBehavesLikeOne)
{
    LRUCache<int, int> cache(0);
    (void)cache.get_or_insert(1, std::make_unique<int>(10));
    ASSERT_TRUE(cache.lookup(1));

    (void)cache.get_or_insert(2, std::make_unique<int>(20));
    EXPECT_FALSE(cache.lookup(1));
    EXPECT_TRUE(cache.lookup(2));
}
