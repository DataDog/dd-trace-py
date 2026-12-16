def test_is_panic_exception():
    from ddtrace.internal.native_exceptions import is_panic_exception

    class PanicException(BaseException):
        pass

    # pyo3_runtime is not normally importable, so PanicException is identified
    # by name rather than by isinstance/issubclass.
    PanicException.__module__ = "pyo3_runtime"

    assert is_panic_exception(PanicException("boom")) is True
    assert is_panic_exception(ValueError("boom")) is False
    assert is_panic_exception(BaseException("boom")) is False


def test_is_recoverable_error():
    from ddtrace.internal.native_exceptions import is_recoverable_error

    class PanicException(BaseException):
        pass

    PanicException.__module__ = "pyo3_runtime"

    assert is_recoverable_error(ValueError("boom")) is True
    assert is_recoverable_error(PanicException("boom")) is True
    assert is_recoverable_error(SystemExit(1)) is False
    assert is_recoverable_error(KeyboardInterrupt()) is False
