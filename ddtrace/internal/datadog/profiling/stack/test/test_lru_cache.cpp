#include <echion/cache.h>

#include <gtest/gtest.h>

#include <memory>

namespace {

int*
get_or_create(LRUCache<int, int>& cache, int key, int value, int* make_calls = nullptr)
{
    return cache.get_or_create(key, [&]() {
        if (make_calls != nullptr) {
            ++*make_calls;
        }
        return std::make_unique<int>(value);
    });
}

bool
contains(LRUCache<int, int>& cache, int key)
{
    return cache.get_or_create(key, []() { return std::unique_ptr<int>(); }) != nullptr;
}

} // namespace

TEST(LRUCache, MissCallsMakeOnceAndHitReturnsSameObjectWithoutMake)
{
    LRUCache<int, int> cache(2);
    int make_calls = 0;

    int* created = get_or_create(cache, 1, 10, &make_calls);
    ASSERT_NE(created, nullptr);
    EXPECT_EQ(*created, 10);
    EXPECT_EQ(make_calls, 1);

    int* hit = get_or_create(cache, 1, 11, &make_calls);
    EXPECT_EQ(hit, created);
    EXPECT_EQ(*hit, 10);
    EXPECT_EQ(make_calls, 1);
}

TEST(LRUCache, EvictsLeastRecentlyUsedEntry)
{
    LRUCache<int, int> cache(2);
    get_or_create(cache, 1, 10);
    get_or_create(cache, 2, 20);
    // Using key 1 makes key 2 the least recently used entry.
    get_or_create(cache, 1, 10);

    get_or_create(cache, 3, 30);

    EXPECT_FALSE(contains(cache, 2));
    EXPECT_TRUE(contains(cache, 1));
    EXPECT_TRUE(contains(cache, 3));
}

TEST(LRUCache, CapacityOneKeepsOnlyNewestEntry)
{
    LRUCache<int, int> cache(1);
    get_or_create(cache, 1, 10);
    int* second = get_or_create(cache, 2, 20);

    EXPECT_FALSE(contains(cache, 1));
    EXPECT_EQ(get_or_create(cache, 2, 21), second);
    EXPECT_EQ(*second, 20);
}

TEST(LRUCache, MakeReturningNullCachesNothing)
{
    LRUCache<int, int> cache(1);
    get_or_create(cache, 1, 10);
    int make_calls = 0;
    auto make_null = [&]() {
        ++make_calls;
        return std::unique_ptr<int>();
    };

    EXPECT_EQ(cache.get_or_create(2, make_null), nullptr);
    EXPECT_EQ(cache.get_or_create(2, make_null), nullptr);
    EXPECT_EQ(make_calls, 2);
    // A failed make() does not evict anything.
    EXPECT_TRUE(contains(cache, 1));
}

TEST(LRUCache, NewestEntrySurvivesInsertAtCapacity)
{
    LRUCache<int, int> cache(2);
    get_or_create(cache, 1, 10);
    get_or_create(cache, 2, 20);

    int* third = get_or_create(cache, 3, 30);

    ASSERT_NE(third, nullptr);
    EXPECT_EQ(*third, 30);
    int make_calls = 0;
    EXPECT_EQ(get_or_create(cache, 3, 31, &make_calls), third);
    EXPECT_EQ(make_calls, 0);
}
