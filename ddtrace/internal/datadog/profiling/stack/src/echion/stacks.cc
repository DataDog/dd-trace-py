#include <echion/stacks.h>

#include <echion/echion_sampler.h>
#include <unordered_set>

#include "dd_wrapper/include/profiler_state.hpp"

void
FrameStack::render(EchionSampler& echion, TruncationStatus truncation)
{
    auto& renderer = echion.renderer();
    auto& registry = Datadog::ProfilerState::get().native_call_registry;

    for (auto it = this->begin(); it != this->end(); ++it) {
        // Frames past the sample's limit would only be counted as dropped; skip the lookups.
        if (renderer.frame_limit_reached()) {
            renderer.mark_truncated(static_cast<size_t>(this->end() - it));
            break;
        }

        auto& frame = *it;

        // The collection runs underneath everything the frame is doing, including a native call
        // such as gc.collect that is still in progress. Locations are leaf-to-root, so the GC
        // frame must be pushed first to render as the innermost callee.
        if (frame.is_in_gc) {
            renderer.render_gc_frame();
        }

        // Inject native frame BEFORE its Python caller.
        // sys.monitoring reports instruction offsets in bytes, while the sampler computes
        // frame.lasti in _Py_CODEUNIT units. Convert to bytes for the registry lookup.
        if (frame.code_object != 0 && frame.lasti >= 0) {
            int offset_bytes = frame.lasti * static_cast<int>(sizeof(_Py_CODEUNIT));
            auto maybe_entry = registry.lookup(frame.code_object, offset_bytes, frame.first_lineno);
            if (maybe_entry) {
                const auto& entry = maybe_entry->get();
                renderer.render_native_frame(entry.name, entry.module);
            }
        }

        renderer.render_frame(frame);
    }

    if (truncation == TruncationStatus::Truncated) {
        renderer.mark_truncated(1);
    }
}

// Unwind Python frames starting from frame_addr and push them onto stack.
// @param seen_frames: Cycle-detection set. Cleared on entry; capacity is reused
//                     by callers (typically EchionSampler::seen_frames_scratch).
// @param max_frames_to_add: Maximum number of frames to add during this walk.
// @param detect_truncation: Whether to probe for another reportable frame after reaching the limit.
// @return: Number of frames added and the truncation detection status.
UnwindResult
unwind_frame(EchionSampler& echion,
             PyObject* frame_addr,
             FrameStack& stack,
             std::unordered_set<PyObject*>& seen_frames,
             size_t max_frames_to_add,
             bool detect_truncation)
{
    seen_frames.clear();
    // Having no remaining frame budget does not prove truncation: frame_addr
    // may be null or lead only through ignored C/interpreter frames.
    if (!detect_truncation && (max_frames_to_add == 0 || stack.size() >= MAX_STACK_UNWIND_SAFETY_LIMIT)) {
        return UnwindResult::Unknown();
    }

    auto result = UnwindResult::Unknown();
    size_t frames_probed_after_limit = 0;
    size_t frames_skipped_before_limit = 0;
    // An unreadable frame ends the chain (Frame::read returns no previous frame for it), but proves nothing
    // about where the thread stack ends.
    bool last_frame_is_invalid = false;
    PyObject* current_frame_addr = frame_addr;
    while (current_frame_addr != NULL) {
        const bool at_limit = result.frames_added >= max_frames_to_add || stack.size() >= MAX_STACK_UNWIND_SAFETY_LIMIT;
        if (at_limit) {
            if (!detect_truncation) {
                return result;
            }
            if (frames_probed_after_limit >= MAX_STACK_UNWIND_SAFETY_LIMIT) {
                // Exhausting the probe budget does not prove another reportable frame exists.
                return result;
            }
            frames_probed_after_limit++;
        }
        if (seen_frames.contains(current_frame_addr)) {
            return result;
        }

        seen_frames.insert(current_frame_addr);
        bool is_in_gc = current_frame_addr == echion.current_gc_frame();

#if PY_VERSION_HEX >= 0x030b0000
        auto maybe_frame = Frame::read(echion,
                                       reinterpret_cast<_PyInterpreterFrame*>(current_frame_addr),
                                       reinterpret_cast<_PyInterpreterFrame**>(&current_frame_addr));
#else
        auto maybe_frame = Frame::read(echion, current_frame_addr, &current_frame_addr);
#endif
        if (!maybe_frame) {
            return result;
        }
        last_frame_is_invalid = &maybe_frame->get() == &INVALID_FRAME;

        if (maybe_frame->get().name == StringTable::C_FRAME) {
            // Skipped frames (C/interpreter frames, and frames cleared by Python 3.14+) do not count
            // toward the output limit, so bound them separately. Exhausting this budget does not prove
            // where the thread stack ends.
            if (!at_limit && ++frames_skipped_before_limit >= MAX_STACK_UNWIND_SAFETY_LIMIT) {
                return result;
            }
            continue;
        }

        // When reporting truncation, confirm that the bounded lookahead found a
        // reportable frame so terminal C/interpreter frames do not produce a false marker.
        if (at_limit) {
            result.truncation = TruncationStatus::Truncated;
            return result;
        }

        // Frame::read returns a shared cache entry. Copy it first and put the
        // address-specific marker only on the Frame owned by this sample.
        Frame sampled_frame = maybe_frame->get();
        sampled_frame.is_in_gc = is_in_gc;
        stack.push_back(sampled_frame);
        result.frames_added++;
        result.has_generator_frame |= sampled_frame.is_generator;
    }

    if (detect_truncation && !last_frame_is_invalid) {
        result.truncation = TruncationStatus::NotTruncated;
    }
    return result;
}

// Convenience variant that owns its own scratch set and delegates to the
// primary overload above. For callers without a reusable scratch set to share.
UnwindResult
unwind_frame(EchionSampler& echion,
             PyObject* frame_addr,
             FrameStack& stack,
             size_t max_frames_to_add,
             bool detect_truncation)
{
    std::unordered_set<PyObject*> local_seen_frames;
    return unwind_frame(echion, frame_addr, stack, local_seen_frames, max_frames_to_add, detect_truncation);
}

Result<UnwindResult>
unwind_python_stack(EchionSampler& echion,
                    PyThreadState* tstate,
                    FrameStack& stack,
                    size_t max_frames,
                    PyThreadState* tstate_remote_addr)
{
    stack.clear();
#if PY_VERSION_HEX >= 0x030b0000
    if (stack_chunk == nullptr) {
        stack_chunk = new StackChunk();
    }

#if PY_VERSION_HEX >= 0x030e0000
    // Re-read current_frame and datastack_chunk directly from the remote tstate
    // immediately before the stack-chunk copy to reduce the race window between
    // the tstate snapshot (taken in for_each_thread) and the unwind.
    // Only Python 3.14+ clears f_executable when it pops a frame, so older
    // versions still read a valid frame from a stale snapshot.
    // Reading current_frame before the chunk ensures that any frame current_frame
    // points to was live at copy time.
    // If a re-read fails, the snapshot values in *tstate are used unchanged.
    if (tstate_remote_addr != nullptr) {
        auto* remote_tstate = reinterpret_cast<char*>(tstate_remote_addr);
        {
            _PyInterpreterFrame* fresh_frame = nullptr;
            if (!copy_type(remote_tstate + offsetof(PyThreadState, current_frame), fresh_frame)) {
                tstate->current_frame = fresh_frame;
            }
        }
        // Re-read datastack_chunk from the remote tstate after current_frame so
        // the chunk captures the state that current_frame was read against.
        {
            _PyStackChunk* fresh_dsc = nullptr;
            if (!copy_type(remote_tstate + offsetof(PyThreadState, datastack_chunk), fresh_dsc)) {
                tstate->datastack_chunk = fresh_dsc;
            }
        }
    }
#else
    (void)tstate_remote_addr;
#endif

    if (!stack_chunk->update(reinterpret_cast<_PyStackChunk*>(tstate->datastack_chunk))) {
        delete stack_chunk;
        stack_chunk = nullptr;
    }
#endif

#if PY_VERSION_HEX >= 0x030d0000
    PyObject* frame_addr = reinterpret_cast<PyObject*>(tstate->current_frame);
#elif PY_VERSION_HEX >= 0x030b0000
    _PyCFrame cframe;
    _PyCFrame* cframe_addr = tstate->cframe;
    if (copy_type(cframe_addr, cframe)) {
        return ErrorKind::FrameError;
    }

    PyObject* frame_addr = reinterpret_cast<PyObject*>(cframe.current_frame);
#else // Python < 3.11
    (void)tstate_remote_addr;
    PyObject* frame_addr = reinterpret_cast<PyObject*>(tstate->frame);
#endif
    return unwind_frame(echion, frame_addr, stack, echion.seen_frames_scratch(), max_frames, true);
}
