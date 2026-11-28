# Per-test line coverage: which test a line belongs to

With native line coverage (CPython 3.12+, see `native_lines.py`), the collector credits each line to the
native context held in the `ctx_native` context variable of the code that runs it, while that context is
active. A test's context is active from its setup to its teardown. A line run with no active context goes
to the process's Shared record: initialiser lines (module and class bodies), suite-scope fixture setups,
and everything else ("unowned").

Only Python source files (`importlib.machinery.SOURCE_SUFFIXES`) are recorded with their lines. A module
that an import loader runs from another kind of file records its file alone, as line 0, in each context
that runs code the module defines after its import. The module's own code records nothing while its body
runs; code in other files that the body calls records as usual. Code that `exec()` runs from such files,
as template engines do, is not recorded (`test_only_python_source_files_are_recorded`,
`test_modules_loaded_from_other_files_record_the_file`). A module whose body raises leaves nothing to record
(`test_module_from_another_file_whose_import_fails_is_not_recorded`), and modules that one loader instance
runs each record their own file (`test_modules_from_other_files_through_one_loader_record_their_files`).
That file entry has known limits:

- The file is the one the module's code names (`co_filename`), as for `.py` files, and it is recorded
  only when that is the module's own file (`__file__`).
- A loader that caches a module's code objects and runs them again on reload or re-import: code of the
  module that ran in an earlier import and that the body calls records the file during the import.
- A loader that runs a module's code itself in `exec_module()`, without `get_code()`: the file is not
  recorded.
- A loader that builds the module's code with `code.replace()` from the code of a `.py` module, sharing
  its nested code objects: those record the other file from then on, and the `.py` module loses their
  lines.
- A coroutine that another context resumes on the line where it was suspended delivers no line event
  there, as for `.py` files: that context does not get the file when that is all it ran of it.
- When instrumenting the module's code fails after its body ran, the failure is logged and the import
  succeeds without the file entry, where the same failure on a `.py` module fails the import.

Work a test starts somewhere else runs for the test when that work carries the test's context:

| Work started by a test | How it carries the context |
| --- | --- |
| A thread (`threading.Thread`) | `threading_coverage.py` sets the creator's context in the thread. On Python 3.14+ the target runs in a context of its own, the one the caller passed or else the one `start()` makes, and the creator's context is written into it when it names none |
| A `ThreadPoolExecutor` work item | `submit()` runs each item in the submitter's context |
| An asyncio task created with the default context | asyncio copies the creator's contextvars context |
| A task created with an explicit `context=` through `loop.create_task()`, `asyncio.create_task()` or `TaskGroup.create_task()` (asyncio's loops and uvloop) | The wrapped `create_task()` writes the creator's context into the given context when it names none. Tasks and callbacks started from that task inherit it |
| A child process (subprocess, multiprocessing) | The child's own collector writes a record that the test's window merges. A multiprocessing pool worker also writes one before it sends each result, when it ran lines since its last one |
| A process forked with `os.fork()` or `os.forkpty()`, by the test or by one of its child processes | The forked process drops the lines it inherited and records the lines it runs from the fork on, for the context that ran the fork. It writes the record at exit, through `os._exit()`, and on SIGTERM unless the signal is ignored or handled outside Python |

A context given to a thread or a task gains `ctx_native` and no other variable
(`test_a_given_context_gains_only_the_tracer_variable`).

While child processes are followed, `os._exit` in the test process is a wrapper that writes the
record of a forked process first, so code that checks the identity of `os._exit` sees the wrapper
(`test_exit_wrapper_is_exit_without_a_forked_record`). The handler that writes a forked process's
record on SIGTERM runs between bytecodes: a call that signals interrupt, such as `time.sleep()`, lets
it run at once (`test_forked_process_blocked_in_a_call_ends_on_sigterm`), and a C call that signals do
not interrupt holds it until the call returns, or until the watchdog below ends the process.

For the same reason, a Python SIGTERM handler can miss the signal for good when it arrives just as the
process blocks, and `Pool.terminate()`, which leaving a `with` block on a pool calls, then waits forever
for that worker. So a pool worker whose SIGTERM action was not a Python function before coverage keeps
that action: `terminate()` ends it at once, as without coverage, and the lines of a task it cuts short
are lost. The record the worker writes before each result holds the lines of the tasks it finished. A
worker that inherits a Python handler, as a fork worker of a process that has one does, keeps coverage's
handler (`test_pool_workers_write_a_record_before_each_result`). In another child process where coverage's
SIGTERM handler replaced the default action, a watchdog in the collector ends the process as that action
would, without its record, when the handler has not started 100 ms after the signal
(`test_sigterm_watchdog_ends_a_child_whose_handler_cannot_start`). The watchdog runs on Linux only: on
other systems such a process can still miss the signal. On Linux too, two cases stay open. A SIGTERM
that arrives after `signal.signal()` set coverage's handler and before the watchdog is armed starts no
countdown. A SIGTERM that arrives while the signal of the watchdog's timer for an earlier countdown is
still pending merges with it, as the kernel keeps one pending SIGTERM per process: the watchdog takes
it for that stale signal and drops it, so the process does not see it.
The child bootstrap's docstring lists the processes that are not recorded.

The ways below start work in a context that names no running test, and its lines go to the Shared record.
Each is shown by a test in `tests/testing/internal/test_native_task_context.py`.

| Work started by a test | Why its lines are not the test's | Shown by |
| --- | --- | --- |
| `loop.call_soon()` with an explicit `context=`, on asyncio's loops or uvloop | Callback scheduling is not wrapped: asyncio schedules every task step through `call_soon()`, so a wrapper would run on each step | `asyncio_call_soon_ctx`, `uvloop_call_soon_ctx` |
| A task built by calling the task type, `asyncio.Task(coro, context=...)`, from Python or from a C extension | `asyncio.Task` is a C type: its constructor is not wrapped | `asyncio_task_direct_ctx`, `c_ext_via_task_type_ctx` |
| A trio system task, `trio.lowlevel.spawn_system_task(..., context=...)` | trio's task creation is not wrapped | `trio_system_task_ctx` |
| A thread or a task given a context that names a test already, such as a copy saved by an earlier test | A value the caller set is never changed: the work runs for the test the context names, and for no test once that test has ended | `thread_ctx_naming_an_ended_test`, `task_ctx_naming_an_ended_test` |

A C extension that calls the loop's `create_task` attribute goes through the wrapper, like Python code
(`c_ext_via_method_ctx`). An event loop other than asyncio's and uvloop's that defines its own
`create_task()`, without calling asyncio's, is not wrapped. The cases that need uvloop or trio run only
where those are installed.

## Where native line coverage runs

Native line coverage runs on CPython 3.12 and later, in builds with the GIL, where the `_linecov` extension
is built: every platform but Windows. The extension and the child process bootstrap are loaded when coverage
starts, so a process that collects no coverage loads neither (`test_coverage_off_session_loads_no_native_module`).

Where native collection should run and does not, coverage is file-level. It does not fall back to the Python
line collector, which would make the test session 50% to 100% slower without saying so;
`_DD_COVERAGE_FILE_LEVEL=false` asks for that collector's lines instead. Each case is logged once per process
and recorded on the test session span. Tests in `tests/testing/internal/test_native_line_coverage_fallback.py`
make each one happen, except Windows, and a real free-threaded build, which is simulated there.

| Reason | Log level | Collected instead |
| --- | --- | --- |
| Python before 3.12 | INFO | lines from the Python collector, as before |
| Windows | INFO | file-level coverage |
| free-threaded build | INFO | file-level coverage |
| extension not found | WARNING | file-level coverage |
| extension failed to load | WARNING | file-level coverage |
| start failed | WARNING | file-level coverage |
| no free sys.monitoring tool slot | WARNING | no coverage |

The session span's `test.code_coverage.fallback` tag gives the reason and what is collected instead, for
example `native line coverage unavailable: start failed (file-level coverage)`. While native collection runs,
the `_dd.ci.code_coverage.native_lines.<name>` tags say which path each start-up self-test chose: `rearm`
(`internal` or `public`), `events` (`INSTRUCTION probes` or `LINE events`), `owner_read` (`cached` or
`PyContextVar_Get`), and `block_probes` (`on` or `off`) when block probes were asked for. Under pytest-xdist
the tags are the workers', which run the tests; a tag whose value differs between workers lists their values,
sorted and separated by `; `. Turning native collection off with `_DD_COVERAGE_NATIVE_LINES=false` is the
user's choice, and nothing is recorded for it.

A tracer set with `sys.settrace` when native collection starts makes the INSTRUCTION probe self-test fail:
coverage.py's default tracer, which pytest-cov starts before Test Optimization does, is one. CPython then runs
that tracer's line handling at every line start whatever this collector does, so `events` reads `LINE events`
and the same lines are recorded. coverage.py run with `COVERAGE_CORE=sysmon` takes a `sys.monitoring` slot of
its own instead, and INSTRUCTION probes stay on.

A failed start is known only once coverage starts. By then the skippable-tests request has gone out without the
header that tells the backend not to fill in the coverage of the tests it skips, so the backend does that work
for nothing.

## Decisions

**No single-context fast path.** While exactly one test's context is active, the line callback
could skip its per-event bookkeeping, and the context would be credited at its next re-arm with
the line starts disabled since the last one. That saves about 20 of the roughly 610 instructions
a line event costs. It adds a mode switch to the hot path: an event owned by another context or
by none, and a context that starts, is suspended or resumes, switch back to the full path first.
The estimate below multiplies the line events of the tests that run with one active context by
20, as percentage points of each suite's instructions with coverage off (CPython 3.12, aarch64).
It is under 0.1 point on every suite.

| Test suite | Events in tests with one active context | Instructions saved | Points |
| --- | --- | --- | --- |
| flask | 176,986 of 176,986 | 3.5M | 0.043 |
| click | 1,185,363 of 1,185,363 | 23.7M | 0.092 |
| httpx | 204,119 of 366,344 | 4.1M | 0.014 |
| django-rest-framework | 379,657 of 398,583 | 7.6M | 0.029 |
| uvicorn | 515,587 of 515,587 | 10.3M | 0.027 |
| fastapi | 3,985,929 of 3,996,321 | 79.7M | 0.022 |
| pydantic | 5,351,324 of 5,385,395 | 107.0M | 0.044 |
| aiohttp | 2,886,461 of 2,886,622 | 57.7M | 0.007 |
