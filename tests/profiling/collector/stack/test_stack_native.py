import sys

import pytest


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Native C frame tracking requires Python 3.12+")
@pytest.mark.subprocess(
    env=dict(
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    )
)
def test_native_frames_detection_numpy_flat() -> None:
    """Test that hashlib.sha256 appears as the top-most native C frame in the profile."""

    import _thread
    import os
    import pathlib
    import tempfile
    import time

    import numpy as np

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils

    FILE_NAME = "test_stack_native.py"

    def loc(function_name: str, filename: str = "", line_no: int = -1) -> pprof_utils.StackLocation:
        return pprof_utils.StackLocation(function_name=function_name, filename=filename, line_no=line_no)

    tmp_path = pathlib.Path(tempfile.mkdtemp())
    test_name = "test_native_frames_detection_hashlib"
    pprof_prefix = str(tmp_path / test_name)

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    def numpy_loop() -> None:
        test_start = time.monotonic()
        while time.monotonic() - test_start < 2:
            mat = np.random.rand(1000, 1000)
            np.matmul(mat, mat)

    with stack.StackCollector():
        numpy_loop()

    ddup.upload()

    all_files_for_pid = sorted([x for x in os.listdir(tmp_path) if ".pprof" in x])
    parent_files = [str(tmp_path / f) for f in all_files_for_pid if f".{str(os.getpid())}." in f]
    profiles = [pprof_utils.parse_profile(f) for f in parent_files]
    profile = pprof_utils.merge_profiles(profiles)
    samples = pprof_utils.get_samples_with_value_type(profile, "cpu-time")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            thread_name="MainThread",
            locations=[loc("matmul"), loc("numpy_loop", FILE_NAME)],
        ),
        print_samples_on_failure=True,
    )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Native C frame tracking requires Python 3.12+")
@pytest.mark.subprocess(
    env=dict(
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    )
)
def test_native_frames_detection_numpy_nested() -> None:
    """Test that numpy.matmul appears as the top-most native C frame in the profile."""

    import _thread
    import os
    import pathlib
    import tempfile
    import time

    import numpy as np

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils

    FILE_NAME = "test_stack_native.py"

    def loc(function_name: str, filename: str = "", line_no: int = -1) -> pprof_utils.StackLocation:
        return pprof_utils.StackLocation(function_name=function_name, filename=filename, line_no=line_no)

    tmp_path = pathlib.Path(tempfile.mkdtemp())
    test_name = "test_native_frames_detection_hashlib"
    pprof_prefix = str(tmp_path / test_name)

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    def numpy_loop() -> None:
        test_start = time.monotonic()
        while time.monotonic() - test_start < 2:
            np.matmul(np.random.rand(1000, 1000), np.random.rand(1000, 1000))

    with stack.StackCollector():
        numpy_loop()

    ddup.upload()

    all_files_for_pid = sorted([x for x in os.listdir(tmp_path) if ".pprof" in x])
    parent_files = [str(tmp_path / f) for f in all_files_for_pid if f".{str(os.getpid())}." in f]
    profiles = [pprof_utils.parse_profile(f) for f in parent_files]
    profile = pprof_utils.merge_profiles(profiles)
    samples = pprof_utils.get_samples_with_value_type(profile, "cpu-time")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            thread_name="MainThread",
            locations=[loc("matmul"), loc("numpy_loop", FILE_NAME)],
        ),
        print_samples_on_failure=True,
    )
