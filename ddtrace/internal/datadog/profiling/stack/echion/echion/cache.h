// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2023 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#include <algorithm>
#include <functional>
#include <list>
#include <memory>
#include <unordered_map>

#include <echion/errors.h>

// Least recently used cache owning its values. A reference returned by lookup() or get_or_insert() stays valid
// until a later get_or_insert() evicts the entry. A capacity of 0 is treated as 1.
template<typename K, typename V>
class LRUCache
{
  public:
    LRUCache(size_t capacity)
      : capacity(std::max<size_t>(capacity, 1))
    {
    }

    Result<std::reference_wrapper<V>> lookup(const K& k);

    // Returns the cached entry for k and marks it most recently used. Inserts v only if k is missing, evicting the
    // least recently used entry if the cache is full; otherwise v is discarded. Callers must use the returned
    // reference, since v may have been discarded. The reference stays valid until a later get_or_insert() evicts
    // the entry. v must not be built using this cache: inserting it may evict entries whose references callers
    // still hold.
    [[nodiscard]] V& get_or_insert(const K& k, std::unique_ptr<V> v);

    void clear()
    {
        items.clear();
        index.clear();
    }

    void postfork_child()
    {
        // At fork, the sampling thread may have been modifying the list
        // mid-operation (e.g., splice in lookup, emplace in get_or_insert). Traversing
        // the list to free nodes (as std::list::clear does) can crash on corrupted
        // pointers. Use placement new to construct fresh empty containers,
        // abandoning the old data (intentional one-time leak).
        new (&items) std::list<std::pair<K, std::unique_ptr<V>>>();
        new (&index) std::unordered_map<K, typename std::list<std::pair<K, std::unique_ptr<V>>>::iterator>();
    }

  private:
    size_t capacity;
    std::list<std::pair<K, std::unique_ptr<V>>> items;
    std::unordered_map<K, typename std::list<std::pair<K, std::unique_ptr<V>>>::iterator> index;
};

template<typename K, typename V>
V&
LRUCache<K, V>::get_or_insert(const K& k, std::unique_ptr<V> v)
{
    if (auto itr = index.find(k); itr != index.end()) {
        items.splice(items.begin(), items, itr->second);
        return *itr->second->second;
    }

    // Check if cache is full
    if (items.size() >= capacity) {
        index.erase(items.back().first);
        items.pop_back();
    }

    // Insert the new item at front of the list
    items.emplace_front(k, std::move(v));

    // Insert in the map
    index[k] = items.begin();

    return *items.front().second;
}

template<typename K, typename V>
Result<std::reference_wrapper<V>>
LRUCache<K, V>::lookup(const K& k)
{
    auto itr = index.find(k);
    if (itr == index.end())
        return ErrorKind::LookupError;

    // Move to the front of the list
    items.splice(items.begin(), items, itr->second);

    return std::reference_wrapper<V>(*(itr->second->second.get()));
}
