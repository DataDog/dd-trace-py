#include <echion/cache.h>

#include <gtest/gtest.h>

#include <memory>

TEST(LRUCache, LookupHitReturnsInsertedValue)
{
    LRUCache<int, int> cache(2);
    int& inserted = cache.get_or_insert(1, std::make_unique<int>(10));

    auto hit = cache.lookup(1);
    ASSERT_TRUE(hit);
    EXPECT_EQ(&hit->get(), &inserted);
    EXPECT_EQ(hit->get(), 10);
}

TEST(LRUCache, LookupMissReturnsLookupError)
{
    LRUCache<int, int> cache(2);
    cache.get_or_insert(1, std::make_unique<int>(10));

    auto miss = cache.lookup(2);
    ASSERT_FALSE(miss);
    EXPECT_EQ(miss.error(), ErrorKind::LookupError);
}

TEST(LRUCache, GetOrInsertMissingKeyReturnsNewValue)
{
    LRUCache<int, int> cache(2);
    auto value = std::make_unique<int>(10);
    int* raw = value.get();

    EXPECT_EQ(&cache.get_or_insert(1, std::move(value)), raw);
}

TEST(LRUCache, GetOrInsertExistingKeyReturnsExistingValue)
{
    LRUCache<int, int> cache(2);
    int& existing = cache.get_or_insert(1, std::make_unique<int>(10));
    auto value = std::make_unique<int>(11);
    int* raw = value.get();

    int& returned = cache.get_or_insert(1, std::move(value));
    EXPECT_NE(&returned, raw);
    EXPECT_EQ(&returned, &existing);
    EXPECT_EQ(returned, 10);

    // The existing key did not take a second slot, so both keys fit.
    cache.get_or_insert(2, std::make_unique<int>(20));
    EXPECT_TRUE(cache.lookup(1));
    EXPECT_TRUE(cache.lookup(2));
}

TEST(LRUCache, EvictsLeastRecentlyUsedEntry)
{
    LRUCache<int, int> cache(2);
    cache.get_or_insert(1, std::make_unique<int>(10));
    cache.get_or_insert(2, std::make_unique<int>(20));
    // Using key 1 makes key 2 the least recently used entry.
    ASSERT_TRUE(cache.lookup(1));

    cache.get_or_insert(3, std::make_unique<int>(30));

    EXPECT_FALSE(cache.lookup(2));
    EXPECT_TRUE(cache.lookup(1));
    EXPECT_TRUE(cache.lookup(3));
}

TEST(LRUCache, GetOrInsertExistingKeyMarksItMostRecentlyUsed)
{
    LRUCache<int, int> cache(2);
    cache.get_or_insert(1, std::make_unique<int>(10));
    cache.get_or_insert(2, std::make_unique<int>(20));
    cache.get_or_insert(1, std::make_unique<int>(11));

    cache.get_or_insert(3, std::make_unique<int>(30));

    EXPECT_FALSE(cache.lookup(2));
    EXPECT_TRUE(cache.lookup(1));
}

TEST(LRUCache, CapacityOneKeepsOnlyNewestEntry)
{
    LRUCache<int, int> cache(1);
    cache.get_or_insert(1, std::make_unique<int>(10));
    int& newest = cache.get_or_insert(2, std::make_unique<int>(20));

    EXPECT_FALSE(cache.lookup(1));
    auto hit = cache.lookup(2);
    ASSERT_TRUE(hit);
    EXPECT_EQ(&hit->get(), &newest);
}

TEST(LRUCache, CapacityZeroBehavesLikeOne)
{
    LRUCache<int, int> cache(0);
    cache.get_or_insert(1, std::make_unique<int>(10));
    ASSERT_TRUE(cache.lookup(1));

    cache.get_or_insert(2, std::make_unique<int>(20));
    EXPECT_FALSE(cache.lookup(1));
    EXPECT_TRUE(cache.lookup(2));
}

TEST(LRUCache, InsertedEntryIsNotEvictedByItsOwnInsert)
{
    LRUCache<int, int> cache(2);
    cache.get_or_insert(1, std::make_unique<int>(10));
    cache.get_or_insert(2, std::make_unique<int>(20));
    auto value = std::make_unique<int>(30);
    int* raw = value.get();

    int& inserted = cache.get_or_insert(3, std::move(value));

    EXPECT_EQ(&inserted, raw);
    auto hit = cache.lookup(3);
    ASSERT_TRUE(hit);
    EXPECT_EQ(&hit->get(), raw);
}
