#include <echion/interp.h>

#include "dd_wrapper/include/profiler_stats.hpp"

#include <limits>

bool
for_each_interp(_PyRuntimeState* runtime, const std::function<void(InterpreterInfo& interp)>& callback)
{
    // TODO: Failed field reads are only counted in the shared copy_memory_error_count; per-field read failure
    // metrics would tell which interpreter field could not be read.
    bool all_interpreter_data_captured = true;

    // Limit interpreter iteration to prevent infinite loops from cycles or corrupted memory.
    // This limit is based on CPython's tachyon profiler (256) and should be more than
    // enough for realistic use cases (most applications use 1 interpreter).
    const size_t MAX_INTERPRETERS = 256;

    char* interp_addr = reinterpret_cast<char*>(runtime->interpreters.head);

    // CPython prepends each new interpreter to the list and assigns its id from an increasing counter, so ids
    // strictly decrease from head to tail (the main interpreter, id 0). A torn read that links back to any
    // already-visited interpreter therefore reaches an id that is not below the previous one, which ends the walk.
    // An interpreter caught mid-insertion is still zero-initialised: with next NULL the walk just ends there, and
    // with next already set (stores can become visible out of order) it is skipped below.
    int64_t prev_id = std::numeric_limits<int64_t>::max();

    // Safety: prevent infinite loops from cycles or corrupted interpreter linked lists
    for (size_t iteration_count = 0; iteration_count < MAX_INTERPRETERS && interp_addr != NULL; ++iteration_count) {

        InterpreterInfo interpreter_info = { 0 };
        interpreter_info.interp = reinterpret_cast<PyInterpreterState*>(interp_addr);
#if PY_VERSION_HEX >= 0x030e0000
        all_interpreter_data_captured &=
          !copy_type(interp_addr + runtime->debug_offsets.interpreter_state.code_object_generation,
                     interpreter_info.code_object_generation);
#endif

        // Always read next pointer first - we need it to advance
        if (copy_type(interp_addr + offsetof(PyInterpreterState, next), interpreter_info.next))
            return false; // Can't read next, can't advance - stop iteration

        if (copy_type(interp_addr + offsetof(PyInterpreterState, id), interpreter_info.id)) {
            // prev_id remains a valid bound for the following interpreters, whose ids are lower still.
            all_interpreter_data_captured = false;
            interp_addr = reinterpret_cast<char*>(interpreter_info.next);
            continue;
        }

        // Only the main interpreter, always last, really has id 0; any other node with id 0 is still being
        // initialised. Skip it without changing prev_id so the older interpreters after it are still sampled.
        if (interpreter_info.id == 0 && interpreter_info.next != nullptr) {
            Datadog::ProfilerStats::add_lock_free(
              Datadog::ProfilerStats::Counter::interpreter_walk_uninitialised_count);
            all_interpreter_data_captured = false;
            interp_addr = reinterpret_cast<char*>(interpreter_info.next);
            continue;
        }

        if (interpreter_info.id >= prev_id) {
            Datadog::ProfilerStats::add_lock_free(Datadog::ProfilerStats::Counter::interpreter_walk_cycle_count);
            return false; // Cycle or corrupted list detected
        }
        prev_id = interpreter_info.id;

#if PY_VERSION_HEX >= 0x030b0000
        if (copy_type(interp_addr + offsetof(PyInterpreterState, threads.head), interpreter_info.tstate_head))
#else
        if (copy_type(interp_addr + offsetof(PyInterpreterState, tstate_head), interpreter_info.tstate_head))
#endif
        {
            all_interpreter_data_captured = false;
            interp_addr = reinterpret_cast<char*>(interpreter_info.next);
            continue;
        }

        callback(interpreter_info);

        // Move to next interpreter
        interp_addr = reinterpret_cast<char*>(interpreter_info.next);
    }

    // Every path through the loop advances interp_addr, so a non-NULL address here means the limit was hit. The
    // interpreters that were captured are still valid, so this does not change the result.
    if (interp_addr != NULL) {
        Datadog::ProfilerStats::add_lock_free(Datadog::ProfilerStats::Counter::interpreter_walk_limit_count);
    }

    return all_interpreter_data_captured;
}
