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
      : capacity(std::max<size_t>(capacity, 1))
    {
        assert(capacity > 0);
    }

    // Returns the cached value for k, marking it most recently used. On a miss, calls make() and caches the
    // std::unique_ptr<V> it returns, evicting the least recently used entry if the cache is full; if make()
    // returns nullptr, nothing is cached and nullptr is returned. The returned pointer stays valid until a
    // later get_or_create() evicts it. A capacity of 0 (rejected by the assert in debug builds) behaves like 1.
    template<typename Make>
    V* get_or_create(const K& k, Make&& make)
    {
        if (auto it = index.find(k); it != index.end()) {
            items.splice(items.begin(), items, it->second);
            return items.front().second.get();
        }

        // Look up, create, then insert: no iterator is held across make(), so it may use the cache for other keys.
        std::unique_ptr<V> v = make();
        if (!v) {
            return nullptr;
        }

        if (!items.empty() && items.size() >= capacity) {
            index.erase(items.back().first);
            items.pop_back();
        }

        items.emplace_front(k, std::move(v));
        index[k] = items.begin();
        return items.front().second.get();
    }

    void clear()
    {
        items.clear();
        index.clear();
    }

    void postfork_child()
    {
        // At fork, the sampling thread may have been modifying the list
        // mid-operation (e.g., splice or emplace in get_or_create). Traversing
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
