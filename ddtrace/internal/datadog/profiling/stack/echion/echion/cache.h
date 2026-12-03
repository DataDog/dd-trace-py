// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2023 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#include <cassert>
#include <functional>
#include <list>
#include <memory>
#include <unordered_map>

#include <echion/errors.h>

template<typename K, typename V>
class LRUCache
{
  public:
    LRUCache(size_t capacity)
      : capacity(capacity)
    {
        assert(capacity > 0);
    }

    Result<std::reference_wrapper<V>> lookup(const K& k);

    void store(const K& k, std::unique_ptr<V> v);

    void clear()
    {
        items.clear();
        index.clear();
    }

    void postfork_child()
    {
        // At fork, the sampling thread may have been modifying the list
        // mid-operation (e.g., splice in lookup, emplace in store). Traversing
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
void
LRUCache<K, V>::store(const K& k, std::unique_ptr<V> v)
{
    auto existing = index.find(k);
    if (existing != index.end()) {
        existing->second->second = std::move(v);
        items.splice(items.begin(), items, existing->second);
        return;
    }

    // Callers keep a reference to the stored value, so even a zero capacity keeps the newest entry.
    if (!items.empty() && items.size() >= capacity) {
        index.erase(items.back().first);
        items.pop_back();
    }

    // Insert the new item at front of the list
    items.emplace_front(k, std::move(v));

    // Insert in the map
    index[k] = items.begin();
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
