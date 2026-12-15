import importlib
import io
import logging
import logging.handlers
import time
from unittest import mock

import pytest

import ddtrace.internal.logger
from ddtrace.internal.logger import LoggingBucket
from ddtrace.internal.logger import get_logger
from ddtrace.internal.logger import logger_name
import ddtrace.internal.logger.setup
from tests.utils import BaseTestCase


ALL_LEVEL_NAMES = ("debug", "info", "warning", "error", "exception", "critical", "fatal")


class LoggerTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()

        self.manager = logging.root.manager
        self.logger_dict = mock.patch.dict(self.manager.loggerDict)
        self.logger_dict.start()
        self.addCleanup(self.logger_dict.stop)

        # Reset to default values
        ddtrace.internal.logger._buckets.clear()
        ddtrace.internal.logger._rate_limit = 60

    def tearDown(self):
        self.manager = None

        # Reset to default values
        ddtrace.internal.logger._buckets.clear()
        ddtrace.internal.logger._rate_limit = 60

        super().tearDown()

    def _make_record(
        self,
        logger,
        msg="test",
        args=(),
        level=logging.INFO,
        fn="module.py",
        lno=5,
        exc_info=(None, None, None),
        func=None,
        extra=None,
    ):
        return logger.makeRecord(logger.name, level, fn, lno, msg, args, exc_info, func, extra)

    def test_get_logger(self):
        """
        When using `get_logger` to get a logger
            When the logger does not exist
                We create a new logging.Logger
            When the logger exists
                We return the expected logger
            When a different logger is requested
                We return a new logging.Logger
            When a Placeholder exists
                We return logging.Logger
        """
        assert self.manager is not None

        # Assert the logger doesn't already exist
        self.assertNotIn("test.logger", self.manager.loggerDict)

        # Fetch a new logger
        log = get_logger("test.logger")
        assert ddtrace.internal.logger.log_filter in log.filters
        self.assertEqual(log.name, "test.logger")
        self.assertEqual(log.level, logging.NOTSET)

        # Ensure it is a logging.Logger
        self.assertIsInstance(log, logging.Logger)
        # Make sure it is stored in all the places we expect
        self.assertEqual(self.manager.getLogger("test.logger"), log)
        self.assertEqual(self.manager.loggerDict["test.logger"], log)

        # Fetch the same logger
        same_log = get_logger("test.logger")
        # Assert we got the same logger
        self.assertEqual(log, same_log)

        # Fetch a different logger
        new_log = get_logger("new.test.logger")
        # Make sure we didn't get the same one
        self.assertNotEqual(log, new_log)

        # If a PlaceHolder is in place of the logger
        # We should return the logging.Logger
        self.assertIsInstance(self.manager.loggerDict["new.test"], logging.PlaceHolder)
        log = get_logger("new.test")
        self.assertEqual(log.name, "new.test")
        self.assertIsInstance(log, logging.Logger)

    @mock.patch("logging.Logger.callHandlers")
    def test_logger_handle_no_limit(self, call_handlers):
        """
        Calling `logging.Logger.handle`
            When no rate limit is set
                Always calls the base `Logger.handle`
        """
        # Configure an INFO logger with no rate limit
        log = get_logger("test.logger")
        log.setLevel(logging.INFO)
        ddtrace.internal.logger._rate_limit = 0

        # Clear buckets in case any were created during logger setup
        ddtrace.internal.logger._buckets.clear()

        # Log a bunch of times very quickly (this is fast)
        for _ in range(1000):
            log.info("test")

        # Assert that we did not perform any rate limiting
        self.assertEqual(call_handlers.call_count, 1000)

        # Our buckets are empty (no rate limit means no buckets should be created)
        self.assertEqual(ddtrace.internal.logger._buckets, dict())

    @mock.patch("logging.Logger.callHandlers")
    def test_logger_handle_debug(self, call_handlers):
        """
        Calling `logging.Logger.handle`
            When effective level is DEBUG
                Always calls the base `Logger.handle`
        """
        # Configure an INFO logger with no rate limit
        log = get_logger("test.logger")
        log.setLevel(logging.DEBUG)
        assert log.getEffectiveLevel() == logging.DEBUG
        assert ddtrace.internal.logger._rate_limit > 0

        # Clear buckets in case any were created during logger setup
        ddtrace.internal.logger._buckets.clear()

        # Log a bunch of times very quickly (this is fast)
        for level in ALL_LEVEL_NAMES:
            log_fn = getattr(log, level)
            for _ in range(1000):
                log_fn("test")

        # Assert that we did not perform any rate limiting
        # DEV: We may have more calls due to asyncrnous tasks (ex: periodic trace writer)
        self.assertGreaterEqual(call_handlers.call_count, 1000 * len(ALL_LEVEL_NAMES))

    @mock.patch("logging.Logger.callHandlers")
    def test_logger_handle_bucket(self, call_handlers):
        """
        When calling `logging.Logger.handle`
            With a record
                We pass it to the base `Logger.handle`
                We create a bucket for tracking
        """
        log = get_logger("test.logger")

        # Create log record and handle it
        record = self._make_record(log)
        first_time = time.monotonic()
        log.handle(record)
        second_time = time.monotonic()

        # We passed to base Logger.handle
        call_handlers.assert_called_once_with(record)

        # We added an bucket entry for this record
        key = (record.name, record.levelno, record.pathname, record.lineno)
        logging_bucket = ddtrace.internal.logger._buckets.get(key)
        self.assertIsInstance(logging_bucket, LoggingBucket)

        # The bucket entry is correct
        assert first_time <= logging_bucket.bucket <= second_time
        self.assertEqual(logging_bucket.skipped, 0)

    @mock.patch("logging.Logger.callHandlers")
    def test_logger_handle_bucket_limited(self, call_handlers):
        """
        When calling `logging.Logger.handle`
            With multiple records in a single time frame
                We pass only the first to the base `Logger.handle`
                We keep track of the number skipped
        """
        log = get_logger("test.logger")

        # Create log record and handle it
        record = self._make_record(log, msg="first")
        first_record = record
        first_time = time.monotonic()
        log.handle(first_record)
        second_time = time.monotonic()

        for _ in range(100):
            record = self._make_record(log)
            # DEV: Use the same timestamp as `first_record` to ensure we are in the same bucket
            record.created = first_record.created
            log.handle(record)

        # We passed to base Logger.handle
        call_handlers.assert_called_once_with(first_record)

        # We added an bucket entry for these records
        key = (record.name, record.levelno, record.pathname, record.lineno)
        logging_bucket = ddtrace.internal.logger._buckets.get(key)
        assert logging_bucket is not None

        # The bucket entry is correct
        assert first_time <= logging_bucket.bucket <= second_time
        self.assertEqual(logging_bucket.skipped, 100)

    @mock.patch("logging.Logger.callHandlers")
    def test_logger_handle_bucket_skipped_msg(self, call_handlers):
        """
        When calling `logging.Logger.handle`
            When a bucket exists for a previous time frame
                We pass only the record to the base `Logger.handle`
                We update the record message to include the number of skipped messages
        """
        log = get_logger("test.logger")

        # Create log record to handle
        original_msg = "hello %s"
        original_args = (1,)
        record = self._make_record(log, msg=original_msg, args=(1,))

        # Create a bucket entry for this record
        key = (record.name, record.levelno, record.pathname, record.lineno)
        bucket = time.monotonic()
        # We want the time bucket to be for an older bucket
        ddtrace.internal.logger._buckets[key] = LoggingBucket(bucket=bucket - 60, skipped=20)

        # Handle our record
        log.handle(record)

        # We passed to base Logger.handle
        call_handlers.assert_called_once_with(record)

        self.assertEqual(record.msg, original_msg + " [20 skipped]")
        self.assertEqual(record.args, original_args)
        self.assertEqual(record.getMessage(), "hello 1 [20 skipped]")

    def test_logger_handle_bucket_key(self):
        """
        When calling `logging.Logger.handle`
            With different log messages
                We use different buckets to limit them
        """
        log = get_logger("test.logger")

        # DEV: This function is inlined in `logger.py`
        def get_key(record):
            return (record.name, record.levelno, record.pathname, record.lineno)

        # Same record signature but different message
        # DEV: These count against the same bucket
        record1 = self._make_record(log, msg="record 1")
        record2 = self._make_record(log, msg="record 2")

        # Different line number (default is `10`)
        record3 = self._make_record(log, lno=10)

        # Different pathnames (default is `module.py`)
        record4 = self._make_record(log, fn="log.py")

        # Different level (default is `logging.INFO`)
        record5 = self._make_record(log, level=logging.WARN)

        # Different logger name
        record6 = self._make_record(log)
        record6.name = "test.logger2"

        # Log all of our records
        all_records = (record1, record2, record3, record4, record5, record6)
        [log.handle(record) for record in all_records]

        buckets = ddtrace.internal.logger._buckets
        # We have 6 records but only end up with 5 buckets
        self.assertEqual(len(buckets), 5)

        # Assert bucket created for the record1 and record2
        bucket1 = buckets[get_key(record1)]
        self.assertEqual(bucket1.skipped, 1)

        bucket2 = buckets[get_key(record2)]
        self.assertEqual(bucket1, bucket2)

        # Assert bucket for the remaining records
        # None of these other messages should have been grouped together
        for record in (record3, record4, record5, record6):
            bucket = buckets[get_key(record)]
            self.assertEqual(bucket.skipped, 0)


@pytest.mark.subprocess(
    ddtrace_run=True,
    env={"DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE": "true"},
    out=lambda _: "MyThread - ERROR - Hello from thread" in _ and "Dummy" not in _,
)
def test_logger_no_dummy_thread_name_after_module_cleanup():
    import logging
    import sys
    from threading import Thread

    logger = logging.getLogger(__name__)
    handler = logging.StreamHandler(sys.stdout)
    formatter = logging.Formatter("%(asctime)s - %(threadName)s - %(levelname)s - %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    t = Thread(target=logger.error, args=("Hello from thread",), name="MyThread")
    t.start()
    t.join()


@pytest.mark.subprocess()
def test_logger_import_does_not_load_setup_or_telemetry():
    # `import ddtrace.internal.logger` runs `ddtrace/__init__.py` first, which sets the logger up. Stub the parent
    # packages so only the logger module's own imports are measured.
    import os
    import sys
    import types

    import ddtrace  # noqa:F401

    root = os.path.dirname(os.path.dirname(ddtrace.__file__))
    for name in [m for m in sys.modules if m == "ddtrace" or m.startswith("ddtrace.")]:
        del sys.modules[name]
    for name, rel in (("ddtrace", "ddtrace"), ("ddtrace.internal", os.path.join("ddtrace", "internal"))):
        stub = types.ModuleType(name)
        stub.__path__ = [os.path.join(root, rel)]
        sys.modules[name] = stub

    import ddtrace.internal.logger  # noqa:F401

    assert "ddtrace.internal.logger.setup" not in sys.modules
    assert "ddtrace.internal.telemetry" not in sys.modules


@pytest.mark.subprocess()
def test_logger_adds_handler_as_default():
    import logging

    import ddtrace  # noqa:F401

    ddtrace_logger = logging.getLogger("ddtrace")

    assert len(ddtrace_logger.handlers) == 1
    assert isinstance(ddtrace_logger.handlers[0], logging.StreamHandler)


@pytest.mark.subprocess(env=dict(DD_TRACE_LOG_STREAM_HANDLER="false"))
def test_logger_does_not_add_handler_when_configured():
    import logging

    import ddtrace  # noqa:F401

    ddtrace_logger = logging.getLogger("ddtrace")
    assert len(ddtrace_logger.handlers) == 0
    assert ddtrace_logger.handlers == []


@pytest.mark.subprocess()
def test_startup_handler_resolves_routing_before_locking():
    import contextlib
    import io
    import logging
    import threading
    from unittest.mock import patch

    from ddtrace.internal.logger.setup import _DDTraceStreamHandler

    handler = _DDTraceStreamHandler()
    record = logging.LogRecord("startup-test", logging.INFO, __file__, 0, "startup", (), None)
    record._ddtrace_startup_log = True
    lookup_started = threading.Event()
    get_logger = logging.getLogger

    def lookup(name=None):
        if name == record.name:
            lookup_started.set()
        return get_logger(name)

    with contextlib.redirect_stdout(io.StringIO()), patch.object(logging, "getLogger", lookup):
        logging._acquireLock()
        worker = threading.Thread(target=handler.handle, args=(record,))
        try:
            worker.start()
            assert lookup_started.wait(5)
            acquired = handler.lock.acquire(timeout=5)
            if acquired:
                handler.lock.release()
        finally:
            logging._releaseLock()
            worker.join(timeout=5)
        assert acquired, "Routing held the handler lock while waiting for logging configuration"
        assert not worker.is_alive()


def test_logger_log_level_from_env(monkeypatch):
    monkeypatch.setenv("_DD_EXAMPLE_DEBUG_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("_DD_EXAMPLE_WARNING_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("_DD_PACKAGE_WITH_UNDERSCORE_SUBMODULE_LOG_LEVEL", "ERROR")

    import ddtrace.internal.logger as dd_logger

    with mock.patch.object(dd_logger, "LOG_LEVEL_TRIE", dd_logger.LoggerPrefix.build_trie()):
        assert get_logger("ddtrace.example.debug.foo.bar").level == logging.DEBUG
        assert get_logger("ddtrace.example.debug.foo").level == logging.DEBUG
        assert get_logger("ddtrace.example.debug").level == logging.DEBUG
        assert get_logger("ddtrace.example").level < logging.DEBUG

        assert get_logger("ddtrace.example.warning.foo.bar").level == logging.WARNING
        assert get_logger("ddtrace.example.warning.foo").level == logging.WARNING
        assert get_logger("ddtrace.example.warning").level == logging.WARNING

        assert get_logger("ddtrace.package_with_underscore.submodule").level == logging.ERROR


@pytest.mark.parametrize(
    "name,expected",
    [
        ("_ddtrace_internal", "ddtrace.internal"),
        ("_ddtrace_internal.module", "ddtrace.internal.module"),
        ("_ddtrace_internal.sub.module", "ddtrace.internal.sub.module"),
        ("_ddtrace_coverage.code", "ddtrace.internal.coverage.code"),
        ("_ddtrace_native.module", "ddtrace.internal.native.module"),
        # A package root that is not listed falls back to ddtrace.<root without the prefix>
        ("_ddtrace_foo.module", "ddtrace.foo.module"),
        ("ddtrace.internal.module", "ddtrace.internal.module"),
        ("other._ddtrace_internal.module", "other._ddtrace_internal.module"),
        ("_ddtrace_", "_ddtrace_"),
    ],
)
def test_get_logger_normalizes_package_module_names(name, expected):
    with mock.patch.dict(logging.root.manager.loggerDict):
        logger = get_logger(name)
        assert logger.name == expected
        assert logger is logging.getLogger(expected)
        assert ddtrace.internal.logger.log_filter in logger.filters
        # Stdlib-logging modules use logger_name directly and land on the same logger.
        assert logger_name(name) == expected


@pytest.mark.parametrize(
    "module_name",
    [
        "ddtrace.internal._runtime_id",
        "ddtrace.internal.atexit",
        "ddtrace.internal.forksafe",
        "ddtrace.internal.native_runtime",
        "ddtrace.internal.packages",
        "ddtrace.internal.utils.formats",
        "ddtrace.internal.test_visibility.coverage_report_utils",
        "ddtrace.internal.utils.entry_points",
        "ddtrace.testing.internal.api_client",
        "ddtrace.testing.internal.cached_file_provider",
        "ddtrace.testing.internal.ci",
        "ddtrace.testing.internal.dynamic_atr_retries",
        "ddtrace.testing.internal.env_tags",
        "ddtrace.testing.internal.git",
        "ddtrace.testing.internal.http",
        "ddtrace.testing.internal.logs",
        "ddtrace.testing.internal.offline_mode",
        "ddtrace.testing.internal.pytest._discovery",
        "ddtrace.testing.internal.pytest.bdd",
        "ddtrace.testing.internal.pytest.plugin",
        "ddtrace.testing.internal.pytest.utils",
        "ddtrace.testing.internal.pytest.xdist",
        "ddtrace.testing.internal.session_manager",
        "ddtrace.testing.internal.settings_data",
        "ddtrace.testing.internal.telemetry",
        "ddtrace.testing.internal.tracer_api.context",
        "ddtrace.testing.internal.tracer_api.coverage",
        "ddtrace.testing.internal.version",
        "ddtrace.testing.internal.writer",
    ],
)
def test_stdlib_logger_modules_use_logger_name(module_name):
    module = importlib.import_module(module_name)
    module_logger = getattr(module, "log", None) or getattr(module, "_log", None) or module.LOG

    assert module_logger.name == logger_name(module.__name__)
    # The name the module gets once ported into its package maps back to the module's current path.
    package = "_ddtrace_testing" if module_name.startswith("ddtrace.testing") else "_ddtrace_internal"
    ported_name = module_name.replace(package.replace("_ddtrace_", "ddtrace.", 1), package, 1)
    assert logger_name(ported_name) == module_name


def test_logger_log_level_from_env_applies_to_moved_code(monkeypatch):
    # The setting keeps the name it had before the code moved out of ddtrace
    monkeypatch.setenv("_DD_INTERNAL_COVERAGE_LOG_LEVEL", "ERROR")
    monkeypatch.setenv("_DD_INTERNAL_MODULE_LOG_LEVEL", "DEBUG")

    with (
        mock.patch.object(ddtrace.internal.logger, "LOG_LEVEL_TRIE", ddtrace.internal.logger.LoggerPrefix.build_trie()),
        mock.patch.dict(logging.root.manager.loggerDict),
    ):
        assert get_logger("_ddtrace_coverage.code").level == logging.ERROR
        assert get_logger("_ddtrace_coverage.code.nested").level == logging.ERROR
        assert get_logger("_ddtrace_internal.module").level == logging.DEBUG
        assert get_logger("_ddtrace_internal.other").level == logging.NOTSET
        assert get_logger("_ddtrace_native.module").level == logging.NOTSET


@pytest.fixture
def restore_ddtrace_logger():
    """Snapshot the state of the ddtrace logger and restore it after the test."""
    logger = logging.getLogger("ddtrace")
    level, handlers = logger.level, list(logger.handlers)
    yield
    for handler in list(logger.handlers):
        if handler not in handlers:
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(level)


@pytest.mark.usefixtures("restore_ddtrace_logger")
def test_configure_logger_applies_to_package_loggers(monkeypatch, tmp_path):
    log_file = tmp_path / "dd.log"
    monkeypatch.setenv("DD_TRACE_LOG_LEVEL", "info")
    monkeypatch.setenv("DD_TRACE_LOG_FILE", str(log_file))
    monkeypatch.setenv("DD_TRACE_LOG_FILE_LEVEL", "INFO")
    ddtrace.internal.logger.setup.configure_ddtrace_logger()

    with (
        mock.patch.object(ddtrace.internal.logger, "_rate_limit", 0),
        mock.patch.dict(logging.root.manager.loggerDict),
    ):
        logger = get_logger("_ddtrace_internal.x")
        assert logger.getEffectiveLevel() == logging.INFO
        logger.info("from-package")
        logger.debug("below-level")

    [file_handler] = [
        h for h in logging.getLogger("ddtrace").handlers if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    file_handler.flush()
    content = log_file.read_text()
    assert "[ddtrace.internal.x]" in content
    assert "from-package" in content
    assert "below-level" not in content


@pytest.mark.subprocess(env=dict(DD_TRACE_DEBUG="1"), err=None)
def test_package_loggers_are_debug_with_trace_debug():
    import logging

    import ddtrace  # noqa:F401
    from ddtrace.internal.logger import get_logger

    for name in ("_ddtrace_internal.module", "_ddtrace_coverage.code", "_ddtrace_native.module"):
        logger = get_logger(name)
        assert logger.name.startswith("ddtrace."), name
        assert logger.getEffectiveLevel() == logging.DEBUG, name


def _product_log_output(*args, exc_message="boom", **kwargs):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = get_logger("ddtrace.test_product_log")
    logger.addHandler(handler)
    try:
        with mock.patch.object(ddtrace.internal.logger, "_rate_limit", 0):
            try:
                raise ValueError(exc_message)
            except ValueError:
                logger.error(*args, **kwargs)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


@pytest.mark.parametrize(
    "settings",
    [
        {"_DD_INTERNAL_LOG_LEVEL": "DEBUG", "_DD_INTERNAL_COVERAGE_LOG_LEVEL": "ERROR"},
        {"_DD_INTERNAL_COVERAGE_LOG_LEVEL": "ERROR", "_DD_INTERNAL_LOG_LEVEL": "DEBUG"},
    ],
    ids=["parent-first", "child-first"],
)
def test_logger_log_level_parent_and_child_in_any_order(monkeypatch, settings):
    for name, level in settings.items():
        monkeypatch.setenv(name, level)

    with (
        mock.patch.object(ddtrace.internal.logger, "LOG_LEVEL_TRIE", ddtrace.internal.logger.LoggerPrefix.build_trie()),
        mock.patch.dict(logging.root.manager.loggerDict),
    ):
        assert get_logger("ddtrace.internal.module").level == logging.DEBUG
        assert get_logger("ddtrace.internal.coverage.code").level == logging.ERROR


def test_logger_log_level_falls_back_to_nearest_configured_ancestor(monkeypatch):
    monkeypatch.setenv("_DD_INTERNAL_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("_DD_INTERNAL_COVERAGE_DETAIL_LOG_LEVEL", "ERROR")

    trie = ddtrace.internal.logger.LoggerPrefix.build_trie()

    assert trie.lookup("ddtrace.internal.coverage.detail.x") == logging.ERROR
    assert trie.lookup("ddtrace.internal.coverage.detail") == logging.ERROR
    # Neither the intermediate node nor an unconfigured sibling has its own level: the ancestor's applies
    assert trie.lookup("ddtrace.internal.coverage") == logging.DEBUG
    assert trie.lookup("ddtrace.internal.coverage.other") == logging.DEBUG
    assert trie.lookup("ddtrace.other") is None


def test_product_log_exception_text_with_format_specifier():
    # The exception text is appended to the message after its arguments are interpolated, so a "%s" in it must
    # neither break the formatting nor lose the record
    output = _product_log_output(
        "failed %s", "arg", exc_info=True, extra={"product": "example"}, exc_message="bad %s value"
    )

    assert "example::failed arg" in output
    assert "ValueError: bad %s value" in output


def test_product_log_formats_exc_info():
    # format_exception takes (type, value, tb) on every supported Python; the single-argument form is 3.10+ only
    output = _product_log_output("failed", exc_info=True, extra={"product": "example"})

    assert "example::failed" in output
    assert "ValueError: boom" in output


@pytest.mark.parametrize("exc_info", [False, True], ids=["plain", "exc-info"])
def test_product_log_too_few_format_args_do_not_raise(exc_info):
    # log_filter runs as a Logger filter, where an exception escapes into the caller instead of being caught by
    # Handler.handleError, so a malformed logging call must not raise
    output = _product_log_output("failed %s %s", 1, exc_info=exc_info, extra={"product": "example"})

    assert "example::failed %s %s" in output


@pytest.mark.parametrize("exc_info", [False, True], ids=["plain", "exc-info"])
def test_product_log_wrong_format_arg_type_does_not_raise(exc_info):
    output = _product_log_output("failed %d", "not a number", exc_info=exc_info, extra={"product": "example"})

    assert "example::failed %d" in output
