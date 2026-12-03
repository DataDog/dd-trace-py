#include <echion/interp.h>

#include <algorithm>
#include <array>

bool
for_each_interp(_PyRuntimeState* runtime, const std::function<void(InterpreterInfo& interp)>& callback)
{
    // TODO: Collect per-reason metrics for interpreter capture failures (field reads and detected cycles).
    bool all_interpreter_data_captured = true;

    // Limit interpreter iteration to prevent infinite loops from cycles or corrupted memory.
    // This limit is based on CPython's tachyon profiler (256) and should be more than
    // enough for realistic use cases (most applications use 1 interpreter).
    const size_t MAX_INTERPRETERS = 256;

    char* interp_addr = reinterpret_cast<char*>(runtime->interpreters.head);
    std::array<char*, MAX_INTERPRETERS> visited_interp_addrs;

    // Safety: prevent infinite loops from cycles or corrupted interpreter linked lists
    for (size_t iteration_count = 0; iteration_count < MAX_INTERPRETERS && interp_addr != NULL; ++iteration_count) {

        // A torn read can link back to any earlier interpreter, not just the previous one.
        const auto visited_end = visited_interp_addrs.begin() + iteration_count;
        if (std::find(visited_interp_addrs.begin(), visited_end, interp_addr) != visited_end) {
            return false; // Cycle detected
        }
        visited_interp_addrs[iteration_count] = interp_addr;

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
            all_interpreter_data_captured = false;
            interp_addr = reinterpret_cast<char*>(interpreter_info.next);
            continue;
        }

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

    return all_interpreter_data_captured;
}
