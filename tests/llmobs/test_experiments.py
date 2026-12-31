"""
To run these tests, you need to set the following environment variables:

- RECORD_REQUESTS=1  # used to delay tests until data is ready from the backend
- DD_APP_KEY=...  # your datadog application key
- DD_API_KEY=...  # your datadog api key

and must have the test agent (>=1.27.0) running locally and configured to use the vcr cassette directory

eg. VCR_CASSETTES_DIRECTORY=tests/cassettes ddapm-test-agent ...
"""

import asyncio
from collections.abc import Generator
import os
import re
import tempfile
import time
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock
import urllib.parse
from uuid import UUID


try:
    from deepeval.metrics import BaseMetric
    from deepeval.test_case import LLMTestCase

    DEEPEVAL_AVAILABLE = True
except ImportError:
    BaseMetric = None  # type: ignore[misc, assignment]
    LLMTestCase = None  # type: ignore[misc, assignment]
    DEEPEVAL_AVAILABLE = False

from unittest import mock

import pytest

import ddtrace
from ddtrace.llmobs._experiment import Dataset
from ddtrace.llmobs._experiment import DatasetRecord
from ddtrace.llmobs._experiment import DatasetRecordNew
from ddtrace.llmobs._experiment import EvaluatorResult
from ddtrace.llmobs._experiment import Experiment
from ddtrace.llmobs._experiment import ExperimentResult
from ddtrace.llmobs._experiment import ExperimentRun
from ddtrace.llmobs._experiment import MultiEvaluatorResult
from ddtrace.llmobs._experiment import RemoteEvaluator
from ddtrace.llmobs._experiment import RemoteEvaluatorError
from ddtrace.llmobs._experiment import SyncExperiment
from ddtrace.llmobs._experiment import _ExperimentRunInfo
from ddtrace.llmobs._experiment import _parse_experiment_result
from ddtrace.llmobs._writer import LLMObsExperimentsClient
from tests.utils import override_global_config


TMP_CSV_FILE = "tmp.csv"
TEST_PROJECT_NAME = os.environ.get("DD_LLMOBS_PROJECT_NAME", "test-project-clean")


def wait_for_backend(sleep_dur=2):
    if os.environ.get("RECORD_REQUESTS", "0") != "0":
        time.sleep(sleep_dur)


def dummy_task(input_data, config):
    return input_data


def faulty_task(input_data, config):
    raise ValueError("This is a test error")


def dummy_evaluator(input_data, output_data, expected_output):
    return int(output_data == expected_output)


def dummy_evaluator_with_extra_return_values(input_data, output_data, expected_output):
    return EvaluatorResult(
        value=expected_output == output_data,
        reasoning="it matches" if expected_output == output_data else "it doesn't match",
        assessment="pass" if expected_output == output_data else "fail",
        metadata={"difficulty": "easy"},
        tags={"task": "question_answering"},
    )


def dummy_evaluator_multi(input_data, output_data, expected_output):
    matches = output_data == expected_output
    return MultiEvaluatorResult(
        {
            "precision": 0.9 if matches else 0.1,
            "recall": 0.8 if matches else 0.2,
        }
    )


def dummy_evaluator_multi_no_prefix(input_data, output_data, expected_output):
    return MultiEvaluatorResult({"precision": 0.5, "recall": 0.6}, prefix=False)


def dummy_evaluator_multi_with_inner_result(input_data, output_data, expected_output):
    return MultiEvaluatorResult(
        {
            "precision": EvaluatorResult(value=0.9, reasoning="close match", assessment="pass", higher_is_better=True),
            "recall": 0.7,
        }
    )


def faulty_evaluator(input_data, output_data, expected_output):
    raise ValueError("This is a test error in evaluator")


def faulty_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
    raise ValueError("This is a test error in a summary evaluator")


def dummy_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
    return len(inputs) + len(outputs) + len(expected_outputs) + len(evaluators_results["dummy_evaluator"])


def dummy_summary_evaluator_using_missing_eval_results(inputs, outputs, expected_outputs, evaluators_results):
    return len(inputs) + len(outputs) + len(expected_outputs) + len(evaluators_results["non_existent_evaluator"])


def dummy_summary_evaluator_multi(inputs, outputs, expected_outputs, evaluators_results):
    return MultiEvaluatorResult(
        {
            "error_rate": EvaluatorResult(
                value=0.9, reasoning="summary error rate", assessment="pass", higher_is_better=False
            ),
            "recall": 0.7,
        }
    )


def dummy_summary_evaluator_collision_a(inputs, outputs, expected_outputs, evaluators_results):
    return MultiEvaluatorResult({"shared": 1}, prefix=False)


def dummy_summary_evaluator_collision_b(inputs, outputs, expected_outputs, evaluators_results):
    return MultiEvaluatorResult({"shared": 2}, prefix=False)


DUMMY_EXPERIMENT_FIRST_RUN_ID = UUID("12345678-abcd-abcd-abcd-123456789012")

# Timestamp in nanoseconds for mocked experiment runs.
# Must be within 24 hours of current time for server validation.
# To regenerate when re-recording cassettes:
#     python3 -c "import time; print(time.time_ns())"
MOCK_TIMESTAMP_NS = 1774556545026105000


def run_info_with_stable_id(iteration: int, run_id: Optional[str] = None) -> _ExperimentRunInfo:
    eri = _ExperimentRunInfo(iteration)
    eri._id = "12345678-abcd-abcd-abcd-123456789012"
    if run_id is not None:
        eri._id = run_id
    return eri


def mock_async_process_record():
    """Context manager that mocks Experiment._process_record with stable IDs and timestamps."""
    from contextlib import contextmanager

    @contextmanager
    def _mock_context():
        with mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record:

            async def mock_process(*args, **kwargs):
                return {
                    "idx": 0,
                    "span_id": "123",
                    "trace_id": "456",
                    "timestamp": MOCK_TIMESTAMP_NS,
                    "output": {"prompt": "What is the capital of France?"},
                    "metadata": {
                        "dataset_record_index": 0,
                        "experiment_name": "test_async_experiment",
                        "dataset_name": "test-dataset-123",
                    },
                    "error": {"message": None, "type": None, "stack": None},
                }

            mock_process_record.side_effect = mock_process
            with mock.patch("ddtrace.llmobs._experiment._ExperimentRunInfo") as mock_experiment_run_info:
                mock_experiment_run_info.return_value = run_info_with_stable_id(0)
                yield

    return _mock_context()


@pytest.fixture
def test_dataset_records() -> list[DatasetRecord]:
    return []


@pytest.fixture
def test_dataset_name(request) -> str:
    from tests.conftest import get_original_test_name

    return f"test-dataset-{get_original_test_name(request)}"


@pytest.fixture
def test_dataset(llmobs, test_dataset_records, test_dataset_name) -> Generator[Dataset, None, None]:
    ds = llmobs.create_dataset(
        dataset_name=test_dataset_name,
        description="A test dataset",
        records=test_dataset_records,
    )

    # When recording the requests, we need to wait for the dataset to be queryable.
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record(llmobs):
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
        )
    ]
    ds = llmobs.create_dataset(dataset_name="test-dataset-123", description="A test dataset", records=records)
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record_w_metadata(llmobs):
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            metadata={"difficulty": "easy"},
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-123-with-metadata", description="A test dataset", records=records
    )
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record_separate_project(llmobs):
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of Massachusetts?"},
            expected_output={"answer": "Boston"},
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-857",
        project_name="boston-project",
        description="A boston dataset",
        records=records,
    )
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record_with_tags(llmobs):
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            tags=["env:prod", "version:1.0"],
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-with-tags",
        description="A test dataset with tags",
        records=records,
    )
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record_with_single_tag(llmobs):
    """Fixture that creates a dataset with a record containing a single tag."""
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of Germany?"},
            expected_output={"answer": "Berlin"},
            tags=["env:staging"],
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-single-tag",
        description="A test dataset with single tag",
        records=records,
    )
    wait_for_backend()
    yield ds
    llmobs._delete_dataset(dataset_id=ds._id)


@pytest.fixture
def test_dataset_one_record_separate_project_with_tags(llmobs):
    """Fixture that creates a dataset in a separate project with a record containing tags."""
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of Massachusetts?"},
            expected_output={"answer": "Boston"},
            tags=["team:ml", "priority:high"],
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-857-tags",
        project_name="boston-project",
        description="A boston dataset with tags",
        records=records,
    )
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


# this fixture is needed because the tmp file call in _writer.py's dataset_bulk_upload
# will result in random names, causing a new POST request every time to the upload endpoint
# leading to repeated CI test failures
@pytest.fixture
def tmp_csv_file_for_upload(llmobs) -> Generator[MagicMock, None, None]:
    stable_dir = tempfile.gettempdir()
    stable_path = os.path.join(stable_dir, TMP_CSV_FILE)
    with open(stable_path, "w"):
        pass

    fake_tmp = MagicMock()
    fake_tmp.__enter__.return_value.name = stable_path

    yield fake_tmp

    if not os.path.exists(stable_path):
        os.remove(stable_path)


@pytest.fixture
def test_dataset_large_num_records(llmobs):
    records = []
    for i in range(3000):
        records.append({"id": f"id_{i}", "input_data": f"input_{i}", "expected_output": f"output_{i}"})

    ds = llmobs.create_dataset(
        dataset_name="test-dataset-large-num-records",
        description="A test dataset with a large number of records",
        records=records,
    )
    wait_for_backend()

    yield ds

    llmobs._delete_dataset(dataset_id=ds._id)


def test_dataset_create_delete(llmobs):
    dataset = llmobs.create_dataset(dataset_name="test-dataset-2", description="A second test dataset")
    assert dataset._id is not None
    assert dataset.url == f"https://app.datadoghq.com/llm/datasets/{dataset._id}"
    assert dataset.project.get("name") == TEST_PROJECT_NAME
    assert dataset.project.get("_id")

    llmobs._delete_dataset(dataset_id=dataset._id)


def test_dataset_create_delete_project_override(llmobs):
    dataset = llmobs.create_dataset(
        dataset_name="test-dataset-2",
        project_name="second project",
        description="A second test dataset",
    )
    assert dataset._id is not None
    assert dataset.url == f"https://app.datadoghq.com/llm/datasets/{dataset._id}"
    assert dataset.project.get("name") == "second project"
    assert dataset.project.get("_id")

    llmobs._delete_dataset(dataset_id=dataset._id)


def test_dataset_url_diff_site(llmobs, test_dataset_one_record):
    with override_global_config(dict(_dd_site="us3.datadoghq.com")):
        dataset = test_dataset_one_record
        assert dataset.url == f"https://us3.datadoghq.com/llm/datasets/{dataset._id}"


def test_dataset_url_diff_site_eu(llmobs, test_dataset_one_record):
    with override_global_config(dict(_dd_site="datadoghq.eu")):
        dataset = test_dataset_one_record
        assert dataset.url == f"https://app.datadoghq.eu/llm/datasets/{dataset._id}"


def test_dataset_url_staging_site(llmobs, test_dataset_one_record):
    with override_global_config(dict(_dd_site="datad0g.com")):
        dataset = test_dataset_one_record
        assert dataset.url == f"https://dd.datad0g.com/llm/datasets/{dataset._id}"


def test_dataset_url_staging_subdomain_org(llmobs, test_dataset_one_record):
    with override_global_config(dict(_dd_site="dd.datad0g.com")):
        dataset = test_dataset_one_record
        assert dataset.url == f"https://dd.datad0g.com/llm/datasets/{dataset._id}"


def test_dataset_as_dataframe(llmobs, test_dataset_one_record):
    dataset = test_dataset_one_record
    df = dataset.as_dataframe()
    assert len(df.columns) == 3
    assert ("tags", "") in df.columns


def test_dataset_csv_missing_input_col(llmobs):
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset.csv")
    with pytest.raises(
        ValueError,
        match=re.escape("Input columns not found in CSV header: ['in998', 'in999']"),
    ):
        llmobs.create_dataset_from_csv(
            csv_path=csv_path,
            dataset_name="test-dataset-good-csv",
            description="A good csv dataset",
            input_data_columns=["in998", "in999"],
            expected_output_columns=["out0"],
        )


def test_dataset_csv_missing_output_col(llmobs):
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset.csv")
    with pytest.raises(
        ValueError,
        match=re.escape("Expected output columns not found in CSV header: ['out999']"),
    ):
        llmobs.create_dataset_from_csv(
            csv_path=csv_path,
            dataset_name="test-dataset-good-csv",
            description="A good csv dataset",
            input_data_columns=["in0", "in1"],
            expected_output_columns=["out999"],
        )


def test_dataset_csv_empty_csv(llmobs):
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/empty.csv")
    with pytest.raises(
        ValueError,
        match=re.escape("CSV file appears to be empty or header is missing."),
    ):
        llmobs.create_dataset_from_csv(
            csv_path=csv_path,
            dataset_name="test-dataset-empty-csv",
            description="not a real csv dataset",
            input_data_columns=["in0", "in1", "in2"],
            expected_output_columns=["out0"],
        )


def test_dataset_pull_non_existent(llmobs):
    with pytest.raises(ValueError):
        llmobs.pull_dataset(dataset_name="test-dataset-non-existent")


def test_dataset_pull_non_existent_project(llmobs):
    with pytest.raises(ValueError):
        llmobs.pull_dataset(dataset_name="test-dataset-non-existent", project_name="some project")


def test_dataset_pull_large_num_records(llmobs, test_dataset_large_num_records):
    pds = llmobs.pull_dataset(dataset_name=test_dataset_large_num_records.name)
    assert pds.project.get("name") == TEST_PROJECT_NAME
    assert pds.project.get("_id")
    assert len(pds) == len(test_dataset_large_num_records)
    assert pds.name == test_dataset_large_num_records.name
    assert pds.description == test_dataset_large_num_records.description
    assert pds.latest_version == test_dataset_large_num_records.latest_version == 1
    assert pds.version == test_dataset_large_num_records.version == 1

    dataset = sorted(pds, key=lambda r: int(r["input_data"].lstrip("input_")))
    for i, d in enumerate(dataset):
        assert d["input_data"] == f"input_{i}"
        assert d["expected_output"] == f"output_{i}"


@pytest.mark.parametrize("test_dataset_records", [[]])
def test_dataset_pull_exists_but_no_records(llmobs, test_dataset, test_dataset_records, test_dataset_name):
    dataset = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert dataset.project.get("name") == TEST_PROJECT_NAME
    assert dataset.project.get("_id")
    assert dataset._id is not None
    assert len(dataset) == 0


def test_dataset_pull_exists_with_record(llmobs):
    name = "test-dataset-one-rec"
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
        )
    ]
    ds = llmobs.create_dataset(dataset_name=name, description="A test dataset", records=records)
    wait_for_backend(10)

    dataset = llmobs.pull_dataset(dataset_name=name)
    assert dataset.project.get("name") == TEST_PROJECT_NAME
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert dataset[0]["expected_output"] == {"answer": "Paris"}
    assert dataset.name == name
    assert dataset.latest_version == 1
    assert dataset.version == 1
    assert dataset[0]["record_id"] != ""
    assert dataset[0]["canonical_id"]

    llmobs._delete_dataset(dataset_id=ds._id)


def test_dataset_pull_with_tags(llmobs, test_dataset_one_record_with_tags):
    """Test that pull_dataset properly passes tags parameter and filters records by tags."""
    tags = ["env:prod", "version:1.0"]
    dataset = llmobs.pull_dataset(dataset_name=test_dataset_one_record_with_tags.name, tags=tags)

    # Verify basic dataset properties
    assert dataset.project.get("name") == "test-project-clean"
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert dataset[0]["expected_output"] == {"answer": "Paris"}
    assert dataset.name == test_dataset_one_record_with_tags.name
    assert dataset.description == test_dataset_one_record_with_tags.description
    assert dataset.latest_version == test_dataset_one_record_with_tags.latest_version == 1
    assert dataset.version == test_dataset_one_record_with_tags.version == 1

    # Verify the record has the expected tags (order-independent comparison)
    assert set(dataset[0]["tags"]) == set(tags)
    # Verify filter_tags are stored in the Dataset object (order-independent comparison)
    assert set(dataset.filter_tags) == set(tags)
    assert len(dataset.filter_tags) == 2
    assert "env:prod" in dataset.filter_tags
    assert "version:1.0" in dataset.filter_tags


def test_dataset_pull_with_nonexistent_tags(llmobs):
    """Test pull_dataset with tags that don't exist on any records returns empty dataset."""

    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            tags=["env:prod", "version:1.0"],
        )
    ]
    ds = llmobs.create_dataset(
        dataset_name="test-dataset-pull-non-exist-tags",
        description="A test dataset with tags",
        records=records,
    )
    wait_for_backend(4)

    # The dataset has tags ["env:prod", "version:1.0"], but we're filtering for non-existent tags
    tags = ["env:nonexistent", "version:99.0"]
    dataset = llmobs.pull_dataset(dataset_name="test-dataset-pull-non-exist-tags", tags=tags)

    # Verify dataset properties
    assert dataset.project.get("name") == "test-project-clean"
    assert dataset.project.get("_id")
    assert dataset.name == "test-dataset-pull-non-exist-tags"
    # Should return 0 records since no records match the non-existent tags
    assert len(dataset) == 0
    # Verify filter_tags are stored even when no records match (order-independent)
    assert set(dataset.filter_tags) == set(tags)

    llmobs._delete_dataset(dataset_id=ds._id)


def test_dataset_pull_with_partial_tag_match(llmobs):
    """Test pull_dataset with a subset of tags returns records that have those tags."""
    ds_name = "test-dataset-pull-tag-partial-match"
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            tags=["env:prod", "version:1.0"],
        )
    ]
    ds = llmobs.create_dataset(dataset_name=ds_name, description="A test dataset with tags", records=records)
    wait_for_backend(4)

    # The dataset has tags ["env:prod", "version:1.0"], filter with just one of them
    tags = ["env:prod"]
    dataset = llmobs.pull_dataset(dataset_name=ds_name, tags=tags)

    # Verify basic dataset properties
    assert dataset.project.get("name") == "test-project-clean"
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert dataset[0]["expected_output"] == {"answer": "Paris"}

    # Record should have all its original tags, not just the filtered ones
    assert "env:prod" in dataset[0]["tags"]
    assert "version:1.0" in dataset[0]["tags"]
    # Verify filter_tags only contains the requested filter
    assert dataset.filter_tags == tags
    assert len(dataset.filter_tags) == 1

    llmobs._delete_dataset(dataset_id=ds._id)


def test_dataset_pull_with_one_matching_one_nonexistent_tag(llmobs):
    """Test pull_dataset with one matching tag and one non-existent tag."""
    ds_name = "test-dataset-pull-tag-1-match-1-non"
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            tags=["env:prod", "version:1.0"],
        )
    ]
    llmobs.create_dataset(dataset_name=ds_name, description="A test dataset with tags", records=records)
    wait_for_backend(4)

    # The dataset has tags ["env:prod", "version:1.0"], filter with one matching and one not
    tags = ["env:prod", "nonexistent:tag"]
    dataset = llmobs.pull_dataset(dataset_name=ds_name, tags=tags)

    # Behavior depends on backend: AND vs OR logic for tags
    # If AND logic: should return 0 records (record doesn't have "nonexistent:tag")
    # If OR logic: should return 1 record (record has "env:prod")
    # Verify filter_tags are stored (order-independent)
    assert set(dataset.filter_tags) == set(tags)
    assert dataset.project.get("name") == "test-project-clean"


def test_dataset_pull_without_tags_returns_all_records(llmobs):
    """Test pull_dataset without tags parameter returns all records regardless of their tags."""
    ds_name = "test-dataset-pull-with-notags"
    records = [
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of France?"},
            expected_output={"answer": "Paris"},
            tags=["env:prod", "version:1.0"],
        )
    ]
    ds = llmobs.create_dataset(dataset_name=ds_name, description="A test dataset with tags", records=records)
    wait_for_backend(4)

    try:
        # Pull without specifying tags
        dataset = llmobs.pull_dataset(dataset_name=ds_name)

        # Verify all records are returned
        assert dataset.project.get("name") == "test-project-clean"
        assert dataset.project.get("_id")
        assert len(dataset) == 1
        assert dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
        assert dataset[0]["expected_output"] == {"answer": "Paris"}
        # Record should still have its tags
        assert "env:prod" in dataset[0]["tags"]
        assert "version:1.0" in dataset[0]["tags"]
        # filter_tags should be None or empty when not filtering
        assert dataset.filter_tags is None or dataset.filter_tags == []
    finally:
        llmobs._delete_dataset(dataset_id=ds._id)


def test_dataset_pull_with_single_tag(llmobs, test_dataset_one_record_with_single_tag):
    """Test pull_dataset with a single tag."""
    tags = ["env:staging"]
    dataset = llmobs.pull_dataset(dataset_name=test_dataset_one_record_with_single_tag.name, tags=tags)

    # Verify basic dataset properties
    assert dataset.project.get("name") == "test-project-clean"
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert dataset[0]["expected_output"] == {"answer": "Berlin"}

    # Verify the record has the expected tag (order-independent comparison)
    assert set(dataset[0]["tags"]) == set(tags)
    # Verify single filter_tag is stored (order-independent comparison)
    assert set(dataset.filter_tags) == set(tags)
    assert len(dataset.filter_tags) == 1
    assert "env:staging" in dataset.filter_tags


def test_dataset_pull_with_tags_and_project(llmobs, test_dataset_one_record_separate_project_with_tags):
    """Test pull_dataset with tags and custom project name."""
    wait_for_backend()
    tags = ["team:ml", "priority:high"]
    dataset = llmobs.pull_dataset(
        dataset_name=test_dataset_one_record_separate_project_with_tags.name,
        project_name="boston-project",
        tags=tags,
    )

    # Verify dataset is from the correct project
    assert dataset.project.get("name") == "boston-project"
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of Massachusetts?"}
    assert dataset[0]["expected_output"] == {"answer": "Boston"}
    assert dataset.name == test_dataset_one_record_separate_project_with_tags.name
    assert dataset.description == test_dataset_one_record_separate_project_with_tags.description
    assert dataset.latest_version == test_dataset_one_record_separate_project_with_tags.latest_version == 1
    assert dataset.version == test_dataset_one_record_separate_project_with_tags.version == 1

    # Verify the record has the expected tags (order-independent comparison)
    assert set(dataset[0]["tags"]) == set(tags)
    # Verify filter_tags are stored (order-independent comparison)
    assert set(dataset.filter_tags) == set(tags)
    assert len(dataset.filter_tags) == 2
    assert "team:ml" in dataset.filter_tags
    assert "priority:high" in dataset.filter_tags


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_pull_w_versions(llmobs, test_dataset, test_dataset_records):
    assert len(test_dataset) == 1
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    test_dataset.append(
        {
            "id": "record-id-2",
            "input_data": {"prompt": "What is the capital of China?"},
            "expected_output": {"answer": "Beijing"},
        }
    )
    test_dataset.push()
    wait_for_backend(4)

    dataset_v2 = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert len(dataset_v2) == 2
    assert dataset_v2[1]["input_data"] == {"prompt": "What is the capital of France?"}
    assert dataset_v2[1]["expected_output"] == {"answer": "Paris"}
    assert dataset_v2[0]["input_data"] == {"prompt": "What is the capital of China?"}
    assert dataset_v2[0]["expected_output"] == {"answer": "Beijing"}
    assert dataset_v2.name == test_dataset.name
    assert dataset_v2.description == test_dataset.description
    assert dataset_v2.latest_version == test_dataset.latest_version == 2
    assert dataset_v2.version == test_dataset.version == 2

    dataset_v1 = llmobs.pull_dataset(dataset_name=test_dataset.name, version=1)
    assert len(dataset_v1) == 1
    assert dataset_v1[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert dataset_v1[0]["expected_output"] == {"answer": "Paris"}
    assert dataset_v1.name == test_dataset.name
    assert dataset_v1.description == test_dataset.description
    assert dataset_v1.latest_version == test_dataset.latest_version == 2
    assert dataset_v1.version == 1


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_pull_w_invalid_version(llmobs, test_dataset, test_dataset_records):
    with pytest.raises(
        ValueError,
        match="Failed to pull dataset records for.*version is greater than the current version or negative",
    ):
        llmobs.pull_dataset(dataset_name=test_dataset.name, version=420)


def test_dataset_pull_from_project(llmobs, test_dataset_one_record_separate_project):
    dataset = llmobs.pull_dataset(
        dataset_name=test_dataset_one_record_separate_project.name,
        project_name="boston-project",
    )
    assert dataset.project.get("name") == "boston-project"
    assert dataset.project.get("_id")
    assert len(dataset) == 1
    assert dataset[0]["input_data"] == {"prompt": "What is the capital of Massachusetts?"}
    assert dataset[0]["expected_output"] == {"answer": "Boston"}
    assert dataset.name == test_dataset_one_record_separate_project.name
    assert dataset.description == test_dataset_one_record_separate_project.description
    assert dataset.latest_version == test_dataset_one_record_separate_project.latest_version == 1
    assert dataset.version == test_dataset_one_record_separate_project.version == 1


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of China?"},
                expected_output={"answer": "Beijing"},
            ),
        ]
    ],
)
def test_dataset_modify_records_multiple_times(llmobs, test_dataset, test_dataset_records):
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    test_dataset.update(
        0,
        DatasetRecordNew(id="record-id-1", input_data={"prompt": "What is the capital of Germany?"}),
    )

    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert "metadata" not in test_dataset[0]
    assert test_dataset[0]["record_id"] != ""

    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of China?"}
    assert test_dataset[1]["expected_output"] == {"answer": "Beijing"}
    assert "metadata" not in test_dataset[1]
    assert test_dataset[1]["record_id"] != ""

    test_dataset.update(0, {"expected_output": {"answer": "Berlin"}})
    test_dataset.update(
        1,
        {
            "input_data": {"prompt": "What is the capital of Mexico?"},
            "metadata": {"difficulty": "easy"},
        },
    )
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Berlin"}
    assert "metadata" not in test_dataset[0]
    assert test_dataset[0]["record_id"] != ""

    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Mexico?"}
    assert test_dataset[1]["expected_output"] == {"answer": "Beijing"}
    assert test_dataset[1]["metadata"] == {"difficulty": "easy"}
    assert test_dataset[1]["record_id"] != ""

    test_dataset.update(1, {"expected_output": None})
    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Mexico?"}
    assert test_dataset[1]["expected_output"] is None
    assert test_dataset[1]["metadata"] == {"difficulty": "easy"}
    assert test_dataset[1]["record_id"] != ""

    test_dataset.push()
    assert len(test_dataset) == 2
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Berlin"}
    assert "metadata" not in test_dataset[0]
    assert test_dataset[0]["record_id"] != ""

    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Mexico?"}
    assert test_dataset[1]["expected_output"] is None
    assert test_dataset[1]["metadata"] == {"difficulty": "easy"}
    assert test_dataset[1]["record_id"] != ""

    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # assert that the version is consistent with a new pull

    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    sds = sorted(ds, key=lambda r: r["input_data"]["prompt"])
    assert sds[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert sds[0]["expected_output"] == {"answer": "Berlin"}
    assert sds[0]["metadata"] == {}

    assert sds[1]["input_data"] == {"prompt": "What is the capital of Mexico?"}
    assert sds[1]["expected_output"] == ""
    assert sds[1]["metadata"] == {"difficulty": "easy"}
    assert len(ds) == 2
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description
    assert ds.latest_version == 2
    assert ds.version == 2


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_modify_single_record(llmobs, test_dataset, test_dataset_records):
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    test_dataset.update(
        0,
        DatasetRecordNew(
            id="record-id-1",
            input_data={"prompt": "What is the capital of Germany?"},
            expected_output={"answer": "Berlin"},
        ),
    )
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Berlin"}
    assert "metadata" not in test_dataset[0]

    test_dataset.push()
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Berlin"}
    assert "metadata" not in test_dataset[0]
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # assert that the version is consistent with a new pull

    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Germany?"}
    assert ds[0]["expected_output"] == {"answer": "Berlin"}
    assert len(ds) == 1
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description
    assert ds.latest_version == 2
    assert ds.version == 2


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_modify_single_record_empty_record(llmobs, test_dataset, test_dataset_records):
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    with pytest.raises(
        ValueError,
        match="invalid update, record should contain at least one of "
        "input_data, expected_output, metadata, or tags to update",
    ):
        test_dataset.update(0, {})


def test_dataset_estimate_size(llmobs, test_dataset):
    test_dataset.append(
        {
            "input_data": {"prompt": "What is the capital of France?"},
            "expected_output": {"answer": "Paris"},
        }
    )
    assert 185 <= test_dataset._estimate_delta_size() <= 210


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_modify_record_on_optional(llmobs, test_dataset, test_dataset_records):
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    test_dataset.update(0, {"expected_output": None})
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] is None
    assert "metadata" not in test_dataset[0]

    test_dataset.push()
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] is None
    assert "metadata" not in test_dataset[0]
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # assert that the version is consistent with a new pull

    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert ds[0]["expected_output"] == ""
    assert len(ds) == 1
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description
    assert ds.latest_version == 2
    assert ds.version == 2


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
                metadata={"difficulty": "easy"},
            )
        ]
    ],
)
def test_dataset_modify_record_on_input(llmobs, test_dataset, test_dataset_records):
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1
    test_dataset.update(0, {"input_data": "A"})
    assert test_dataset[0]["input_data"] == "A"
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset[0]["metadata"] == {"difficulty": "easy"}

    test_dataset.push()
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    assert test_dataset[0]["input_data"] == "A"
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset[0]["metadata"] == {"difficulty": "easy"}
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    wait_for_backend(4)

    # assert that the version is consistent with a new pull

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds[0]["input_data"] == "A"
    assert ds[0]["expected_output"] == {"answer": "Paris"}
    assert ds[0]["metadata"] == {"difficulty": "easy"}
    assert len(ds) == 1
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description
    assert ds.latest_version == 2
    assert ds.version == 2


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_append(llmobs, test_dataset):
    test_dataset.append(
        DatasetRecordNew(
            id="record-id-2",
            input_data={"prompt": "What is the capital of Italy?"},
            expected_output={"answer": "Rome"},
        )
    )
    assert len(test_dataset) == 2
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert len(test_dataset) == 2
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert test_dataset[1]["expected_output"] == {"answer": "Rome"}
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 2
    # note: it looks like dataset order is not deterministic
    assert ds[1]["input_data"] == {"prompt": "What is the capital of France?"}
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_extend(llmobs, test_dataset):
    test_dataset.extend(
        [
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Italy?"},
                expected_output={"answer": "Rome"},
            ),
            DatasetRecordNew(
                id="record-id-3",
                input_data={"prompt": "What is the capital of Sweden?"},
                expected_output={"answer": "Stockholm"},
            ),
        ]
    )
    assert len(test_dataset) == 3
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert len(test_dataset) == 3
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert test_dataset[1]["expected_output"] == {"answer": "Rome"}
    assert test_dataset[2]["input_data"] == {"prompt": "What is the capital of Sweden?"}
    assert test_dataset[2]["expected_output"] == {"answer": "Stockholm"}
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 3
    # order is non deterministic
    input_data_set = {r["input_data"]["prompt"] for r in ds}
    assert input_data_set == {
        "What is the capital of France?",
        "What is the capital of Italy?",
        "What is the capital of Sweden?",
    }
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            )
        ]
    ],
)
def test_dataset_append_no_expected_output(llmobs, test_dataset):
    test_dataset.append(DatasetRecordNew(id="record-id-2", input_data={"prompt": "What is the capital of Sealand?"}))
    assert len(test_dataset) == 2
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert len(test_dataset) == 2
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of France?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Sealand?"}
    assert "expected_output" not in test_dataset[1]
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 2
    # note: it looks like dataset order is not deterministic
    assert ds[1]["input_data"] == {"prompt": "What is the capital of France?"}
    assert ds[1]["expected_output"] == {"answer": "Paris"}
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Sealand?"}
    assert ds[0]["expected_output"] is None
    assert ds.name == test_dataset.name
    assert ds.description == test_dataset.description


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Italy?"},
                expected_output={"answer": "Rome"},
            ),
        ],
    ],
)
def test_dataset_delete(llmobs, test_dataset):
    test_dataset.delete(0)
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2
    assert len(test_dataset) == 1
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Rome"}
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 1
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert ds[0]["expected_output"] == {"answer": "Rome"}


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(id="record-id-1", input_data={"prompt": "What is the capital of Nauru?"}),
            DatasetRecordNew(id="record-id-2", input_data={"prompt": "What is the capital of Sealand?"}),
        ],
    ],
)
def test_dataset_delete_no_expected_output(llmobs, test_dataset):
    test_dataset.delete(1)
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2
    assert len(test_dataset) == 1
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Nauru?"}
    assert "expected_output" not in test_dataset[0]
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 1
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Nauru?"}
    assert ds[0]["expected_output"] is None


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Italy?"},
                expected_output={"answer": "Rome"},
            ),
        ],
    ],
)
def test_dataset_delete_after_update(llmobs, test_dataset):
    test_dataset.update(0, {"input_data": "A"})
    assert test_dataset[0]["input_data"] == "A"
    assert test_dataset[0]["expected_output"] == {"answer": "Paris"}
    assert "metadata" not in test_dataset[0]
    assert len(test_dataset) == 2

    test_dataset.delete(0)
    assert len(test_dataset) == 1
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    wait_for_backend()
    test_dataset.push()
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2
    assert len(test_dataset) == 1
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Rome"}
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 1
    assert ds[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert ds[0]["expected_output"] == {"answer": "Rome"}


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Italy?"},
                expected_output={"answer": "Rome"},
            ),
        ],
    ],
)
def test_dataset_delete_after_append(llmobs, test_dataset):
    test_dataset.append({"id": "record-id-3", "input_data": "A", "expected_output": 1})
    test_dataset.append({"id": "record-id-4", "input_data": "B", "expected_output": 2})
    test_dataset.append({"id": "record-id-5", "input_data": {"prompt": "What is the capital of Sweden?"}})

    test_dataset.delete(2)
    test_dataset.delete(2)
    test_dataset.delete(0)
    # all that remains should be Italy and Sweden questions
    assert len(test_dataset) == 2
    assert test_dataset.latest_version == 1
    assert test_dataset.version == 1

    assert len(test_dataset._new_records_by_record_id) == 1
    assert len(test_dataset._deleted_record_ids) == 1

    wait_for_backend()
    test_dataset.push()
    assert test_dataset.latest_version == 2
    assert test_dataset.version == 2
    assert len(test_dataset) == 2
    assert test_dataset[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert test_dataset[0]["expected_output"] == {"answer": "Rome"}
    assert test_dataset[1]["input_data"] == {"prompt": "What is the capital of Sweden?"}
    assert "expected_output" not in test_dataset[1]
    assert test_dataset.name == test_dataset.name
    assert test_dataset.description == test_dataset.description

    # check that a pulled dataset matches the pushed dataset
    wait_for_backend()
    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds.latest_version == 2
    assert ds.version == 2
    assert len(ds) == 2
    sds = sorted(ds, key=lambda r: r["input_data"]["prompt"])
    assert sds[0]["input_data"] == {"prompt": "What is the capital of Italy?"}
    assert sds[0]["expected_output"] == {"answer": "Rome"}
    assert sds[1]["input_data"] == {"prompt": "What is the capital of Sweden?"}
    assert sds[1]["expected_output"] is None


def test_project_create_new_project(llmobs):
    project = llmobs._instance._dne_client.project_create_or_get(name="test-project-dne-sdk")
    assert project.get("_id") == "905824bc-ccec-4444-a48d-401931d5065b"
    assert project.get("name") == "test-project-dne-sdk"


def test_project_get_existing_project(llmobs):
    project = llmobs._instance._dne_client.project_create_or_get(name=TEST_PROJECT_NAME)
    assert project.get("_id")
    assert project.get("name") == TEST_PROJECT_NAME


def test_experiment_invalid_task_type_raises(llmobs, test_dataset_one_record):
    with pytest.raises(TypeError, match="task must be a callable function."):
        llmobs.experiment("test_experiment", 123, test_dataset_one_record, [dummy_evaluator])


def test_experiment_invalid_task_signature_raises(llmobs, test_dataset_one_record):
    with pytest.raises(TypeError, match="Task function must have 'input_data' and 'config' parameters."):

        def my_task(not_input):
            pass

        llmobs.experiment("test_experiment", my_task, test_dataset_one_record, [dummy_evaluator])
    with pytest.raises(TypeError, match="Task function must have 'input_data' and 'config' parameters."):

        def my_task(input_data, not_config):
            pass

        llmobs.experiment("test_experiment", my_task, test_dataset_one_record, [dummy_evaluator])


def test_experiment_invalid_dataset_raises(llmobs):
    with pytest.raises(TypeError, match="Dataset must be an LLMObs Dataset object."):
        llmobs.experiment("test_experiment", dummy_task, 123, [dummy_evaluator])


def test_experiment_invalid_evaluators_type_raises(llmobs, test_dataset_one_record):
    with pytest.raises(
        TypeError,
        match="Evaluators must be a list of callable functions or BaseEvaluator instances.",
    ):
        llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [])
    with pytest.raises(
        TypeError,
        match="Evaluator 123 must be callable or an instance of BaseEvaluator.",
    ):
        llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [123])


def test_experiment_invalid_evaluator_signature_raises(llmobs, test_dataset_one_record):
    expected_err = "Evaluator function must have parameters ('input_data', 'output_data', 'expected_output')."
    with pytest.raises(TypeError, match=re.escape(expected_err)):

        def my_evaluator_missing_expected_output(input_data, output_data):
            pass

        llmobs.experiment(
            "test_experiment",
            dummy_task,
            test_dataset_one_record,
            [my_evaluator_missing_expected_output],
        )
    with pytest.raises(TypeError, match=re.escape(expected_err)):

        def my_evaluator_missing_input(output_data, expected_output):
            pass

        llmobs.experiment(
            "test_experiment",
            dummy_task,
            test_dataset_one_record,
            [my_evaluator_missing_input],
        )
    with pytest.raises(TypeError, match=re.escape(expected_err)):

        def my_evaluator_missing_output(input_data, expected_output):
            pass

        llmobs.experiment(
            "test_experiment",
            dummy_task,
            test_dataset_one_record,
            [my_evaluator_missing_output],
        )


def test_project_name_set(run_python_code_in_subprocess):
    env = os.environ.copy()
    pypath = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))]
    if "PYTHONPATH" in env:
        pypath.append(env["PYTHONPATH"])
    env.update({"PYTHONPATH": ":".join(pypath), "DD_TRACE_ENABLED": "0"})
    out, err, status, pid = run_python_code_in_subprocess(
        """
from ddtrace.llmobs import LLMObs

LLMObs.enable(ml_app="ml-app", project_name="test-project-123")
assert LLMObs._project_name == "test-project-123"
""",
        env=env,
    )
    assert status == 0, err


def test_project_name_set_env(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    pypath = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))]
    if "PYTHONPATH" in env:
        pypath.append(env["PYTHONPATH"])
    env.update(
        {
            "PYTHONPATH": ":".join(pypath),
            "DD_TRACE_ENABLED": "0",
            "DD_LLMOBS_PROJECT_NAME": "test-project-123",
            "DD_LLMOBS_ENABLED": "1",
        }
    )
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace.llmobs import LLMObs

assert LLMObs._project_name == "test-project-123"
""",
        env=env,
    )
    assert status == 0, err


def test_project_name_not_set_env(ddtrace_run_python_code_in_subprocess):
    env = os.environ.copy()
    pypath = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))]
    if "PYTHONPATH" in env:
        pypath.append(env["PYTHONPATH"])
    env.update(
        {
            "PYTHONPATH": ":".join(pypath),
            "DD_TRACE_ENABLED": "0",
            "DD_LLMOBS_ENABLED": "1",
        }
    )
    out, err, status, pid = ddtrace_run_python_code_in_subprocess(
        """
from ddtrace.llmobs import LLMObs
from ddtrace.llmobs._constants import DEFAULT_PROJECT_NAME

assert LLMObs._project_name == DEFAULT_PROJECT_NAME
""",
        env=env,
    )
    assert status == 0, err


def test_experiment_init(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        description="lorem ipsum",
    )
    assert exp._experiment.name == "test_experiment"
    assert exp._experiment._task == dummy_task
    assert exp._experiment._dataset == test_dataset_one_record
    assert exp._experiment._evaluators == [dummy_evaluator]
    assert exp._experiment._project_name == TEST_PROJECT_NAME
    assert exp._experiment._description == "lorem ipsum"
    assert exp._experiment._project_id is None
    assert exp._experiment._run_name is None
    assert exp._experiment._id is None


def test_experiment_create(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        description="This is a test experiment",
        tags={"tag1": "value1", "tag2": "value2"},
        config={"models": ["gpt-4.1"]},
    )
    project = llmobs._instance._dne_client.project_create_or_get(TEST_PROJECT_NAME)
    project_id = project.get("_id")
    exp_id, exp_run_name = llmobs._instance._dne_client.experiment_create(
        exp._experiment.name,
        exp._experiment._dataset._id,
        project_id,
        exp._experiment._dataset.latest_version,
        exp._experiment._config,
    )
    assert exp_id is not None
    assert exp_run_name.startswith("test_experiment")


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Canada?"},
                expected_output={"answer": "Ottawa"},
            ),
        ]
    ],
)
def test_experiment_run_task(llmobs, test_dataset, test_dataset_records):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset,
        [dummy_evaluator],
        config={"models": ["gpt-4.1"]},
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 2
    assert task_results[0] == {
        "idx": 0,
        "span_id": mock.ANY,
        "trace_id": mock.ANY,
        "timestamp": mock.ANY,
        "duration": mock.ANY,
        "span_name": "dummy_task",
        "output": {"prompt": "What is the capital of France?"},
        "metadata": {
            "dataset_record_index": 0,
            "experiment_name": "test_experiment",
            "dataset_name": "test-dataset-test_experiment_run_task[test_dataset_records0]",
        },
        "error": mock.ANY,
    }
    assert task_results[1] == {
        "idx": 1,
        "span_id": mock.ANY,
        "trace_id": mock.ANY,
        "timestamp": mock.ANY,
        "duration": mock.ANY,
        "span_name": "dummy_task",
        "output": {"prompt": "What is the capital of Canada?"},
        "metadata": {
            "dataset_record_index": 1,
            "experiment_name": "test_experiment",
            "dataset_name": "test-dataset-test_experiment_run_task[test_dataset_records0]",
        },
        "error": mock.ANY,
    }


def test_experiment_run_task_error(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", faulty_task, test_dataset_one_record, [dummy_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    assert task_results == [
        {
            "idx": 0,
            "span_id": mock.ANY,
            "trace_id": mock.ANY,
            "timestamp": mock.ANY,
            "duration": mock.ANY,
            "span_name": "faulty_task",
            "output": None,
            "metadata": {
                "dataset_record_index": 0,
                "experiment_name": "test_experiment",
                "dataset_name": "test-dataset-123",
            },
            "error": mock.ANY,
        }
    ]
    assert task_results[0]["error"]["message"] == "This is a test error"
    assert task_results[0]["error"]["stack"] is not None
    assert task_results[0]["error"]["type"] == "builtins.ValueError"


def test_experiment_run_task_error_raises(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", faulty_task, test_dataset_one_record, [dummy_evaluator])
    with pytest.raises(
        RuntimeError,
        match=re.compile(
            "Error on record 0: This is a test error\n.*ValueError.*in faulty_task.*",
            flags=re.DOTALL,
        ),
    ):
        asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=True))


def test_experiment_run_evaluators(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_evaluator": {"value": False, "error": None}},
    }


def test_experiment_run_evaluators_with_extra_return_values(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator_with_extra_return_values],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "dummy_evaluator_with_extra_return_values": dict(
                value=False,
                error=None,
                reasoning="it doesn't match",
                assessment="fail",
                metadata={"difficulty": "easy"},
                tags={"task": "question_answering"},
            )
        },
    }


def test_experiment_run_evaluators_multi_value(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator_multi])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "dummy_evaluator_multi-precision": {"value": 0.1, "error": None},
            "dummy_evaluator_multi-recall": {"value": 0.2, "error": None},
        },
    }


def test_experiment_run_evaluators_multi_value_no_prefix(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator_multi_no_prefix])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "precision": {"value": 0.5, "error": None},
            "recall": {"value": 0.6, "error": None},
        },
    }


def test_experiment_run_evaluators_multi_value_with_inner_result(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator_multi_with_inner_result],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "dummy_evaluator_multi_with_inner_result-precision": {
                "value": 0.9,
                "error": None,
                "reasoning": "close match",
                "assessment": "pass",
                "higher_is_better": True,
            },
            "dummy_evaluator_multi_with_inner_result-recall": {"value": 0.7, "error": None},
        },
    }


def test_experiment_generate_metrics_multi_value(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator_multi_with_inner_result],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    metrics = exp._experiment._generate_metrics_for_record(task_results[0], eval_results[0])
    assert len(metrics) == 2
    labels = sorted(m["label"] for m in metrics)
    assert labels == [
        "dummy_evaluator_multi_with_inner_result-precision",
        "dummy_evaluator_multi_with_inner_result-recall",
    ]
    precision_metric = next(m for m in metrics if m["label"].endswith("-precision"))
    assert precision_metric["score_value"] == 0.9
    assert precision_metric["reasoning"] == "close match"
    assert precision_metric["assessment"] == "pass"
    assert precision_metric["higher_is_better"] is True
    assert "higher_is_better" not in next(m for m in metrics if m["label"].endswith("-recall"))


def test_evaluator_higher_is_better_is_independent_of_metadata():
    result = EvaluatorResult(value=0, metadata={"higher_is_better": True}, higher_is_better=False)
    assert result.higher_is_better is False
    assert result.metadata == {"higher_is_better": True}
    assert EvaluatorResult(value=0, metadata=result.metadata).higher_is_better is None


def test_evaluator_higher_is_better_requires_boolean():
    with pytest.raises(TypeError, match="must be a boolean"):
        EvaluatorResult(value=5, higher_is_better="false")


@pytest.mark.parametrize("value", [True, "pass", None, {}])
def test_evaluator_higher_is_better_requires_score(value):
    with pytest.raises(TypeError, match="numeric score"):
        EvaluatorResult(value=value, higher_is_better=False)


def test_multi_evaluator_result_validation():
    with pytest.raises(ValueError):
        MultiEvaluatorResult({})
    with pytest.raises(TypeError):
        MultiEvaluatorResult("not a dict")
    with pytest.raises(ValueError):
        MultiEvaluatorResult({"invalid name!": 1})


def test_experiment_run_evaluators_multi_value_class_based(llmobs, test_dataset_one_record):
    from ddtrace.llmobs._experiment import BaseEvaluator

    class MultiClassEvaluator(BaseEvaluator):
        def __init__(self):
            super().__init__(name="multi_class_evaluator")

        def evaluate(self, context):
            return MultiEvaluatorResult({"a": 1, "b": EvaluatorResult(value=2, reasoning="r")})

    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [MultiClassEvaluator()])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "multi_class_evaluator-a": {"value": 1, "error": None},
            "multi_class_evaluator-b": {"value": 2, "error": None, "reasoning": "r"},
        },
    }


def test_experiment_run_evaluators_label_collision_warns(llmobs, test_dataset_one_record, caplog):
    """Two evaluators emitting the same label on the same row should log a warning."""
    import logging

    def evaluator_a(input_data, output_data, expected_output):
        return MultiEvaluatorResult({"shared": 1}, prefix=False)

    def evaluator_b(input_data, output_data, expected_output):
        return MultiEvaluatorResult({"shared": 2}, prefix=False)

    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [evaluator_a, evaluator_b])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    with caplog.at_level(logging.WARNING, logger="ddtrace.llmobs._experiment"):
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert any("Evaluator label collision" in r.message and "shared" in r.message for r in caplog.records)
    # Last writer wins — deterministic for the same gather order is not guaranteed, so just assert
    # the surviving value is one of the two emitted values.
    assert eval_results[0]["evaluations"]["shared"]["value"] in (1, 2)


def test_experiment_run_summary_evaluators(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_evaluator": {"value": False, "error": None}},
    }
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    )
    assert len(summary_eval_results) == 1
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_summary_evaluator": {"value": 4, "error": None}},
    }


def test_experiment_run_summary_evaluators_multi_value(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator_multi],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    )
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "dummy_summary_evaluator_multi-error_rate": {
                "value": 0.9,
                "error": None,
                "reasoning": "summary error rate",
                "assessment": "pass",
                "higher_is_better": False,
            },
            "dummy_summary_evaluator_multi-recall": {"value": 0.7, "error": None},
        },
    }


def test_experiment_generate_metrics_summary_multi_value(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator_multi],
    )
    run_info = run_info_with_stable_id(0)
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    )
    run_result = exp._experiment._merge_results(run_info, task_results, eval_results, summary_eval_results)
    metrics = exp._experiment._generate_metrics_from_exp_results(run_result)

    summary_labels = sorted(m["label"] for m in metrics if m["label"].startswith("dummy_summary_evaluator_multi-"))
    assert summary_labels == [
        "dummy_summary_evaluator_multi-error_rate",
        "dummy_summary_evaluator_multi-recall",
    ]
    error_metric = next(m for m in metrics if m["label"] == "dummy_summary_evaluator_multi-error_rate")
    assert error_metric["score_value"] == 0.9
    assert error_metric["reasoning"] == "summary error rate"
    assert error_metric["assessment"] == "pass"
    assert error_metric["higher_is_better"] is False


def test_experiment_run_summary_evaluators_label_collision_warns(llmobs, test_dataset_one_record, caplog):
    import logging

    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator_collision_a, dummy_summary_evaluator_collision_b],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    with caplog.at_level(logging.WARNING, logger="ddtrace.llmobs._experiment"):
        summary_eval_results = asyncio.run(
            exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
        )
    assert any("Summary evaluator label collision" in r.message and "shared" in r.message for r in caplog.records)
    assert summary_eval_results[-1]["evaluations"]["shared"]["value"] in (1, 2)


def test_experiment_run_evaluators_error(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [faulty_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"faulty_evaluator": {"value": None, "error": mock.ANY, "status": "ERROR"}},
    }
    err = eval_results[0]["evaluations"]["faulty_evaluator"]["error"]
    assert err["message"] == "This is a test error in evaluator"
    assert err["type"] == "ValueError"
    assert err["stack"] is not None


def test_experiment_run_summary_evaluators_error(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[faulty_summary_evaluator],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_evaluator": {"value": False, "error": None}},
    }
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    )
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {"faulty_summary_evaluator": {"value": None, "error": mock.ANY}},
    }
    err = summary_eval_results[0]["evaluations"]["faulty_summary_evaluator"]["error"]
    assert err["message"] == "This is a test error in a summary evaluator"
    assert err["type"] == "ValueError"
    assert err["stack"] is not None


def test_experiment_summary_evaluators_missing_eval_error(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator_using_missing_eval_results],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_evaluator": {"value": False, "error": None}},
    }
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    )
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "dummy_summary_evaluator_using_missing_eval_results": {
                "value": None,
                "error": mock.ANY,
            }
        },
    }
    err = summary_eval_results[0]["evaluations"]["dummy_summary_evaluator_using_missing_eval_results"]["error"]
    assert err["message"] == "'non_existent_evaluator'"
    assert err["type"] == "KeyError"
    assert err["stack"] is not None


def test_experiment_run_evaluators_error_raises(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [faulty_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    with pytest.raises(RuntimeError, match="Evaluator faulty_evaluator failed on row 0"):
        asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=True))


def test_experiment_run_summary_evaluators_error_raises(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[faulty_summary_evaluator],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    with pytest.raises(RuntimeError, match="Summary evaluator faulty_summary_evaluator failed"):
        asyncio.run(exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=True))


def test_experiment_summary_eval_missing_results_raises(llmobs, test_dataset_one_record):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],
        summary_evaluators=[dummy_summary_evaluator_using_missing_eval_results],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(task_results) == 1
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    with pytest.raises(
        RuntimeError,
        match="Summary evaluator dummy_summary_evaluator_using_missing_eval_results failed",
    ):
        asyncio.run(exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=True))


def test_experiment_task_retry_succeeds_after_failure(llmobs, test_dataset_one_record):
    call_count = 0

    def flaky_task(input_data, config):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ValueError("transient error")
        return input_data

    exp = llmobs.experiment("test_experiment", flaky_task, test_dataset_one_record, [dummy_evaluator])
    task_results = asyncio.run(
        exp._experiment._run_task(
            1, run=run_info_with_stable_id(0), raise_errors=False, max_retries=2, retry_delay=lambda _: 0
        )
    )
    assert len(task_results) == 1
    assert task_results[0]["output"] is not None
    assert task_results[0]["error"]["message"] is None
    assert len(exp._experiment._retries) == 1
    assert "attempt 1/3" in exp._experiment._retries[0]


def test_experiment_evaluator_retry_succeeds_after_failure(llmobs, test_dataset_one_record):
    call_count = 0

    def flaky_evaluator(input_data, output_data, expected_output):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ValueError("transient eval error")
        return 1

    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [flaky_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(
        exp._experiment._run_evaluators(task_results, raise_errors=False, max_retries=2, retry_delay=lambda _: 0)
    )
    assert len(eval_results) == 1
    assert eval_results[0]["evaluations"]["flaky_evaluator"]["value"] == 1
    assert eval_results[0]["evaluations"]["flaky_evaluator"]["error"] is None
    assert len(exp._experiment._retries) == 1
    assert "attempt 1/3" in exp._experiment._retries[0]


def test_experiment_max_retries_negative_raises(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
    with pytest.raises(ValueError, match="max_retries must be >= 0"):
        exp.run(max_retries=-1)


def test_experiment_merge_results(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    merged_results = exp._experiment._merge_results(run_info_with_stable_id(0), task_results, eval_results, None)

    assert len(merged_results.rows) == 1
    assert merged_results.run_iteration == 1
    assert merged_results.run_id is not None
    exp_result = merged_results.rows[0]
    assert exp_result["idx"] == 0
    assert exp_result["record_id"] != ""
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp_result["timestamp"] == mock.ANY
    assert exp_result["span_id"] == mock.ANY
    assert exp_result["trace_id"] == mock.ANY
    assert exp_result["evaluations"] == {"dummy_evaluator": {"value": False, "error": None}}
    assert exp_result["metadata"] == {
        "dataset_record_index": 0,
        "experiment_name": "test_experiment",
        "dataset_name": "test-dataset-123",
        "tags": mock.ANY,
    }
    assert exp_result["metadata"]["tags"][0].startswith("ddtrace.version:")
    assert exp_result["error"] == {"message": None, "type": None, "stack": None}


def test_experiment_merge_err_results(llmobs, test_dataset_one_record):
    exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [faulty_evaluator])
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
    merged_results = exp._experiment._merge_results(run_info_with_stable_id(0), task_results, eval_results, None)

    assert len(merged_results.rows) == 1
    assert merged_results.run_iteration == 1
    assert merged_results.run_id is not None
    exp_result = merged_results.rows[0]
    assert exp_result["idx"] == 0
    assert exp_result["record_id"] != ""
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp_result["timestamp"] == mock.ANY
    assert exp_result["span_id"] == mock.ANY
    assert exp_result["trace_id"] == mock.ANY
    assert exp_result["evaluations"] == {"faulty_evaluator": {"value": None, "error": mock.ANY, "status": "ERROR"}}
    assert exp_result["evaluations"]["faulty_evaluator"]["error"] == {
        "message": "This is a test error in evaluator",
        "type": "ValueError",
        "stack": mock.ANY,
    }
    assert exp_result["metadata"] == {
        "dataset_record_index": 0,
        "experiment_name": "test_experiment",
        "dataset_name": "test-dataset-123",
        "tags": mock.ANY,
    }
    assert exp_result["metadata"]["tags"][0].startswith("ddtrace.version:")
    assert exp_result["error"] == {"message": None, "type": None, "stack": None}


def test_experiment_run(llmobs, test_dataset_one_record):
    with mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record:
        # This is to ensure that the eval event post request contains the same span/trace IDs and timestamp.
        mock_process_record.return_value = {
            "idx": 0,
            "span_id": "123",
            "trace_id": "456",
            "timestamp": MOCK_TIMESTAMP_NS,
            "output": {"prompt": "What is the capital of France?"},
            "metadata": {
                "dataset_record_index": 0,
                "experiment_name": "test_experiment",
                "dataset_name": "test-dataset-123",
            },
            "error": {"message": None, "type": None, "stack": None},
        }
        with mock.patch("ddtrace.llmobs._experiment._ExperimentRunInfo") as mock_experiment_run_info:
            # this is to ensure that the UUID for the run is always the same
            mock_experiment_run_info.return_value = run_info_with_stable_id(0)
            exp = llmobs.experiment(
                "test_experiment",
                dummy_task,
                test_dataset_one_record,
                [dummy_evaluator],
            )
            exp._experiment._tags = {
                "ddtrace.version": "1.2.3"
            }  # FIXME: this is a hack to set the tags for the experiment
            exp_results = exp.run()

    assert len(exp_results.get("summary_evaluations")) == 0
    assert len(exp_results.get("rows")) == 1
    assert len(exp_results.get("runs")) == 1
    assert len(exp_results.get("runs")[0].summary_evaluations) == 0
    assert len(exp_results.get("runs")[0].rows) == 1
    exp_result = exp_results.get("rows")[0]
    assert exp_result["idx"] == 0
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp.url == f"https://app.datadoghq.com/llm/experiments/{exp._experiment._id}"

    project = llmobs._instance._dne_client.project_create_or_get(name=TEST_PROJECT_NAME)
    assert project.get("_id")
    assert project.get("name") == TEST_PROJECT_NAME
    assert exp._experiment._project_id == project.get("_id")
    assert exp._experiment._project_name == project.get("name")


def test_experiment_run_w_different_project(llmobs, test_dataset_one_record):
    with mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record:
        # This is to ensure that the eval event post request contains the same span/trace IDs and timestamp.
        mock_process_record.return_value = {
            "idx": 0,
            "span_id": "123",
            "trace_id": "456",
            "timestamp": MOCK_TIMESTAMP_NS,
            "output": {"prompt": "What is the capital of France?"},
            "metadata": {
                "dataset_record_index": 0,
                "experiment_name": "test_experiment",
                "dataset_name": "test-dataset-123",
            },
            "error": {"message": None, "type": None, "stack": None},
        }
        with mock.patch("ddtrace.llmobs._experiment._ExperimentRunInfo") as mock_experiment_run_info:
            # this is to ensure that the UUID for the run is always the same
            mock_experiment_run_info.return_value = run_info_with_stable_id(0)
            exp = llmobs.experiment(
                "test_experiment",
                dummy_task,
                test_dataset_one_record,
                [dummy_evaluator],
                project_name="new-different-project",
            )
            exp._experiment._tags = {
                "ddtrace.version": "1.2.3"
            }  # FIXME: this is a hack to set the tags for the experiment
            exp_results = exp.run()

    assert len(exp_results["summary_evaluations"]) == 0
    assert len(exp_results["rows"]) == 1
    exp_result = exp_results["rows"][0]
    assert exp_result["idx"] == 0
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp.url == f"https://app.datadoghq.com/llm/experiments/{exp._experiment._id}"

    project = llmobs._instance._dne_client.project_create_or_get(name="new-different-project")
    assert project.get("_id") == "c4b49fb5-7b16-46e1-86f0-de5800e8a56c"
    assert project.get("name") == "new-different-project"
    assert exp._experiment._project_id == project.get("_id")
    assert exp._experiment._project_name == project.get("name")


def test_experiment_run_w_summary(llmobs, test_dataset_one_record):
    with mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record:
        # This is to ensure that the eval event post request contains the same span/trace IDs and timestamp.
        mock_process_record.return_value = {
            "idx": 0,
            "span_id": "123",
            "trace_id": "456",
            "timestamp": MOCK_TIMESTAMP_NS,
            "output": {"prompt": "What is the capital of France?"},
            "metadata": {
                "dataset_record_index": 0,
                "experiment_name": "test_experiment",
                "dataset_name": "test-dataset-123",
            },
            "error": {"message": None, "type": None, "stack": None},
        }
        with mock.patch("ddtrace.llmobs._experiment._ExperimentRunInfo") as mock_experiment_run_info:
            # this is to ensure that the UUID for the run is always the same
            mock_experiment_run_info.return_value = run_info_with_stable_id(0)
            exp = llmobs.experiment(
                "test_experiment",
                dummy_task,
                test_dataset_one_record,
                [dummy_evaluator],
                summary_evaluators=[dummy_summary_evaluator],
            )
            exp._experiment._tags = {
                "ddtrace.version": "1.2.3"
            }  # FIXME: this is a hack to set the tags for the experiment
            exp_results = exp.run()

    assert len(exp_results["summary_evaluations"]) == 1
    summary_eval = exp_results["summary_evaluations"]["dummy_summary_evaluator"]
    assert summary_eval["value"] == 4
    assert summary_eval["error"] is None
    assert len(exp_results["rows"]) == 1
    exp_result = exp_results["rows"][0]
    assert exp_result["idx"] == 0
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp.url == f"https://app.datadoghq.com/llm/experiments/{exp._experiment._id}"


class TestRerunEvaluators:
    def test_experiment_run_stores_result(self, llmobs, test_dataset_one_record):
        """run() stores the result on self.result."""
        with (
            mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record,
            mock.patch.object(
                llmobs._instance._dne_client,
                "experiment_create",
                return_value=("mock-exp-id", "test_experiment"),
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            mock_process_record.return_value = {
                "idx": 0,
                "span_id": "123",
                "trace_id": "456",
                "timestamp": MOCK_TIMESTAMP_NS,
                "output": {"prompt": "What is the capital of France?"},
                "metadata": {},
                "error": {"message": None, "type": None, "stack": None},
            }
            exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
            result = exp.run()

        assert exp.result is result

    def test_experiment_rerun_evaluators_skips_task(self, llmobs, test_dataset_one_record):
        """rerun_evaluators() must not call _process_record again for successful rows."""

        run_info = run_info_with_stable_id(0)
        prior_row = {
            "idx": 0,
            "record_id": "record-id-1",
            "span_id": "abc",
            "trace_id": "def",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"prompt": "What is the capital of France?"},
            "output": {"prompt": "What is the capital of France?"},
            "expected_output": {"answer": "Paris"},
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        first_result: ExperimentResult = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = first_result
        exp._experiment._id = "mock-original-exp-id"
        exp._experiment._project_id = "mock-project-id"

        with (
            mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record,
            mock.patch.object(
                llmobs._instance._dne_client,
                "experiment_create",
                return_value=("new-rerun-exp-id", "test_experiment-rerun"),
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            new_result = exp.rerun_evaluators(evaluators=[dummy_evaluator])

        # _process_record must not be called at all on re-run
        assert mock_process_record.call_count == 0
        # Output is preserved from the prior result
        assert new_result.result["runs"][0].rows[0]["output"] == prior_row["output"]
        # New span IDs are generated — they must differ from the originals
        assert new_result.result["runs"][0].rows[0]["span_id"] != "abc"
        assert new_result.result["runs"][0].rows[0]["trace_id"] != "def"
        # span_id is a stringified 64-bit int; trace_id is a 32-char hex string.
        assert int(new_result.result["runs"][0].rows[0]["span_id"]) > 0
        assert re.fullmatch(r"[0-9a-f]{32}", new_result.result["runs"][0].rows[0]["trace_id"])
        # rerun returns a new SyncExperiment; the original experiment is unchanged
        assert new_result is not exp
        assert new_result.result is not first_result
        assert exp.result is first_result

    def test_experiment_rerun_raises_on_task_errors(self, llmobs, test_dataset_one_record):
        """missing_task_strategy='raise' (default) should raise if a prior row has an error."""

        run_info = run_info_with_stable_id(0)
        error_run = ExperimentRun(
            run_info,
            {},
            [
                {
                    "idx": 0,
                    "record_id": "r0",
                    "span_id": "s1",
                    "trace_id": "t1",
                    "timestamp": 1000,
                    "duration": 500_000_000,
                    "span_name": "my_task",
                    "input": {"prompt": "What is the capital of France?"},
                    "output": None,
                    "expected_output": {"answer": "Paris"},
                    "evaluations": {},
                    "metadata": {},
                    "error": {"message": "task failed", "type": "ValueError", "stack": None},
                }
            ],
        )
        previous: ExperimentResult = {"summary_evaluations": {}, "rows": error_run.rows, "runs": [error_run]}
        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = previous

        with pytest.raises(ValueError, match="task error"):
            exp.rerun_evaluators(evaluators=[dummy_evaluator])

    def test_experiment_rerun_skip_strategy(self, llmobs):
        """missing_task_strategy='skip' drops failed rows and evaluates only successful ones."""

        run_info = run_info_with_stable_id(0)
        mixed_run = ExperimentRun(
            run_info,
            {},
            [
                {
                    "idx": 0,
                    "record_id": "r0",
                    "span_id": "s1",
                    "trace_id": "t1",
                    "timestamp": 1000,
                    "duration": 500_000_000,
                    "span_name": "my_task",
                    "input": {"prompt": "What is the capital of France?"},
                    "output": {"prompt": "What is the capital of France?"},
                    "expected_output": {"answer": "Paris"},
                    "evaluations": {},
                    "metadata": {},
                    "error": {"message": None, "type": None, "stack": None},
                },
                {
                    "idx": 1,
                    "record_id": "r1",
                    "span_id": "s2",
                    "trace_id": "t2",
                    "timestamp": 1001,
                    "duration": 500_000_000,
                    "span_name": "my_task",
                    "input": {"prompt": "What is the capital of Germany?"},
                    "output": None,
                    "expected_output": {"answer": "Berlin"},
                    "evaluations": {},
                    "metadata": {},
                    "error": {"message": "task failed", "type": "ValueError", "stack": None},
                },
            ],
        )
        previous: ExperimentResult = {"summary_evaluations": {}, "rows": mixed_run.rows, "runs": [mixed_run]}

        # Use a pulled experiment to avoid backend calls; fallback_records are built from prior rows.
        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        exp.result = previous
        with (
            mock.patch.object(
                llmobs._instance._dne_client,
                "experiment_create",
                return_value=("new-rerun-exp-id", "test_experiment-rerun"),
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            new_result = exp.rerun_evaluators(evaluators=[dummy_evaluator], missing_task_strategy="skip")

        assert len(new_result.result["runs"][0].rows) == 1
        assert new_result.result["runs"][0].rows[0]["idx"] == 0

    def test_experiment_rerun_invalid_strategy(self, llmobs, test_dataset_one_record):
        """An unrecognised missing_task_strategy should raise immediately."""

        run_info = run_info_with_stable_id(0)
        good_run = ExperimentRun(
            run_info,
            {},
            [
                {
                    "idx": 0,
                    "record_id": "r0",
                    "span_id": "s1",
                    "trace_id": "t1",
                    "timestamp": 1000,
                    "duration": 500_000_000,
                    "span_name": "my_task",
                    "input": {"prompt": "What is the capital of France?"},
                    "output": {"prompt": "What is the capital of France?"},
                    "expected_output": {"answer": "Paris"},
                    "evaluations": {},
                    "metadata": {},
                    "error": {"message": None, "type": None, "stack": None},
                }
            ],
        )
        previous: ExperimentResult = {"summary_evaluations": {}, "rows": good_run.rows, "runs": [good_run]}
        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = previous

        with pytest.raises(ValueError, match="missing_task_strategy"):
            exp.rerun_evaluators(evaluators=[dummy_evaluator], missing_task_strategy="unknown")

    def test_experiment_rerun_no_prior_result(self, llmobs, test_dataset_one_record):
        """rerun_evaluators() raises ValueError when called before run() or LLMObs.pull_experiment()."""
        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        with pytest.raises(ValueError, match="No previous result"):
            exp.rerun_evaluators(evaluators=[dummy_evaluator])

    def test_experiment_rerun_requires_evaluators(self, llmobs, test_dataset_one_record):
        """rerun_evaluators() raises ValueError when no evaluators are available."""

        run_info = run_info_with_stable_id(0)
        good_run = ExperimentRun(
            run_info,
            {},
            [
                {
                    "idx": 0,
                    "record_id": "r0",
                    "span_id": "s1",
                    "trace_id": "t1",
                    "timestamp": 1000,
                    "duration": 500_000_000,
                    "span_name": "my_task",
                    "input": {"prompt": "Q"},
                    "output": {"answer": "A"},
                    "expected_output": {"answer": "A"},
                    "evaluations": {},
                    "metadata": {},
                    "error": {"message": None, "type": None, "stack": None},
                }
            ],
        )
        previous: ExperimentResult = {"summary_evaluations": {}, "rows": good_run.rows, "runs": [good_run]}
        # Explicit empty list → no evaluators available → should raise
        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = previous

        with pytest.raises(ValueError, match="No evaluators provided"):
            exp.rerun_evaluators(evaluators=[])

    def test_experiment_rerun_creates_new_experiment_with_parent_id(self, llmobs, test_dataset_one_record):
        """rerun_evaluators() creates a new child experiment with parent_experiment_id set."""

        run_info = run_info_with_stable_id(0)
        prior_row = {
            "idx": 0,
            "record_id": "record-id-1",
            "span_id": "abc",
            "trace_id": "def",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"prompt": "What is the capital of France?"},
            "output": {"prompt": "What is the capital of France?"},
            "expected_output": {"answer": "Paris"},
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        prior_result: ExperimentResult = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = prior_result
        original_id = "mock-original-exp-id"
        exp._experiment._id = original_id
        exp._experiment._project_id = "mock-project-id"

        create_calls = []

        def capture_create(*args, **kwargs):
            create_calls.append(kwargs if kwargs else args)
            return ("new-rerun-exp-id", "test_experiment-rerun")

        with (
            mock.patch.object(llmobs._instance._dne_client, "experiment_create", side_effect=capture_create),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            exp.rerun_evaluators(evaluators=[dummy_evaluator])

        # experiment_create IS called once for the re-run experiment
        assert len(create_calls) == 1
        # parent_experiment_id is set to the original experiment's id
        assert create_calls[0]["parent_experiment_id"] == original_id
        # The original experiment ID is unchanged on the parent SyncExperiment
        assert exp._experiment._id == original_id

    def test_experiment_run_without_task_raises(self, llmobs):
        """Calling run() on a pulled experiment (no task/dataset) must raise ValueError."""
        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        with pytest.raises(ValueError, match="task and dataset are required to run an experiment from scratch"):
            exp.run()

    def test_experiment_rerun_without_task_succeeds(self, llmobs):
        """rerun_evaluators() after LLMObs.pull_experiment() emits span copies with new IDs in eval metrics."""
        row = {
            "record_id": "r1",
            "idx": 0,
            "span_id": "abc",
            "trace_id": "def",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"question": "What is the capital of France?"},
            "expected_output": {"answer": "Paris"},
            "output": {"answer": "Paris"},
            "metadata": {},
            "evaluations": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        run_info = _ExperimentRunInfo(run_interation=0)
        prior_run = ExperimentRun(run_info, summary_evaluations={}, rows=[row])
        prior_result = {"runs": [prior_run], "rows": [row], "summary_evaluations": {}}

        exp = _make_pulled_experiment(llmobs, exp_id="mock-experiment-id", evaluators=[dummy_evaluator])
        exp.result = prior_result

        call_kwargs = {}
        new_experiment_ids: list[str] = []

        def capture_create(*args, **kwargs):
            # Return a fake new experiment id
            new_id = "new-rerun-experiment-id"
            new_experiment_ids.append(new_id)
            return new_id, "test_experiment-rerun-12345"

        def capture_eval_post(experiment_id, events, tags, spans=None):
            call_kwargs["experiment_id"] = experiment_id
            call_kwargs["events"] = events
            call_kwargs["spans"] = spans

        with (
            mock.patch.object(llmobs._instance._dne_client, "experiment_create", side_effect=capture_create),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post", side_effect=capture_eval_post),
        ):
            new_result = exp.rerun_evaluators(evaluators=[dummy_evaluator])

        assert new_result is not exp
        assert new_result.result is not prior_result
        result_row = new_result.result["runs"][0].rows[0]
        # Output is preserved from the pulled data
        assert result_row["output"] == {"answer": "Paris"}
        # New span IDs are generated — they must differ from the originals
        assert result_row["span_id"] != "abc"
        assert result_row["trace_id"] != "def"
        # span_id is a stringified 64-bit int (rand64bits); trace_id is a 32-char hex (128-bit).
        assert int(result_row["span_id"]) > 0
        assert re.fullmatch(r"[0-9a-f]{32}", result_row["trace_id"])
        # A new child experiment was created
        assert len(new_experiment_ids) == 1
        # Eval metrics and span copies are posted to the new experiment
        assert call_kwargs.get("experiment_id") == "new-rerun-experiment-id"
        assert len(call_kwargs.get("events", [])) > 0
        # Eval metrics reference the new span/trace IDs (not original "abc"/"def")
        for metric in call_kwargs["events"]:
            assert metric["span_id"] == result_row["span_id"]
            assert metric["trace_id"] == result_row["trace_id"]
        # Span copies are sent with new IDs and an offset timestamp
        assert call_kwargs["spans"] is not None
        assert len(call_kwargs["spans"]) == 1
        span_copy = call_kwargs["spans"][0]
        assert span_copy["span_id"] == result_row["span_id"]
        assert span_copy["trace_id"] == result_row["trace_id"]
        assert span_copy["start_ns"] != MOCK_TIMESTAMP_NS
        # parent_experiment_span_id links span copy back to the original span
        assert "parent_experiment_span_id:abc" in span_copy["tags"]
        assert span_copy["meta"]["parent_experiment_span_id"] == "abc"

    def test_rerun_preserves_all_span_fields(self, llmobs):
        """rerun_evaluators() preserves duration, span_name, input, output, expected_output, and
        record_id from the prior result (e.g. populated via LLMObs.pull_experiment()) into the new result rows.
        """
        run_info = _ExperimentRunInfo(run_interation=0)
        prior_row = {
            "idx": 0,
            "record_id": "rec-uuid-1",
            "span_id": "original-span",
            "trace_id": "original-trace",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 798_832_000,
            "span_name": "generate_capital",
            "input": {"question": "What is the capital of China?"},
            "output": "Beijing",
            "expected_output": "Beijing",
            "evaluations": {},
            "metadata": {"difficulty": "easy"},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        prior_result = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        exp.result = prior_result

        posted_spans = []

        def capture_eval_post(experiment_id, events, tags, spans=None):
            if spans:
                posted_spans.extend(spans)

        with (
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_create", return_value=("new-rerun-exp-id", "test-exp-rerun")
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post", side_effect=capture_eval_post),
        ):
            new_result = exp.rerun_evaluators(evaluators=[dummy_evaluator])

        result_row = new_result.result["runs"][0].rows[0]

        # Span identity is regenerated — new IDs, different from the originals.
        # span_id is a stringified 64-bit int (rand64bits); trace_id is a 32-char hex (128-bit).
        assert result_row["span_id"] != "original-span"
        assert result_row["trace_id"] != "original-trace"
        assert int(result_row["span_id"]) > 0
        assert re.fullmatch(r"[0-9a-f]{32}", result_row["trace_id"])

        # All span metadata from the pulled result is preserved in the new rows
        assert result_row["duration"] == 798_832_000
        assert result_row["span_name"] == "generate_capital"
        assert result_row["input"] == {"question": "What is the capital of China?"}
        assert result_row["output"] == "Beijing"
        assert result_row["expected_output"] == "Beijing"
        assert result_row["record_id"] == "rec-uuid-1"

        # parent_experiment_span_id is set on the posted span copy — links back to original span
        assert len(posted_spans) == 1
        span_copy = posted_spans[0]
        assert "parent_experiment_span_id:original-span" in span_copy["tags"]
        assert span_copy["meta"]["parent_experiment_span_id"] == "original-span"

    def test_experiment_rerun_span_copies_carry_new_run_id_and_iteration(self, llmobs):
        """Span copies emitted during rerun_evaluators() must carry the new run_id and run_iteration,
        not the stale values from the original run().
        """
        run_info = _ExperimentRunInfo(run_interation=0)
        prior_row = {
            "idx": 0,
            "record_id": "rec-1",
            "span_id": "orig-span",
            "trace_id": "orig-trace",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "task",
            "input": {"q": "hi"},
            "output": "hello",
            "expected_output": "hello",
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        prior_result = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = _make_pulled_experiment(llmobs, exp_id="original-exp-id", evaluators=[dummy_evaluator])
        exp.result = prior_result
        # Stamp stale run_id / run_iteration as if a prior run() happened
        exp._experiment._tags["run_id"] = "stale-run-uuid"
        exp._experiment._tags["run_iteration"] = "999"

        posted_tags: list[list[str]] = []

        def capture_eval_post(experiment_id, events, tags, spans=None):
            posted_tags.append(list(tags))

        with (
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_create", return_value=("new-rerun-id", "test-exp-rerun")
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post", side_effect=capture_eval_post),
        ):
            exp.rerun_evaluators(evaluators=[dummy_evaluator])

        assert len(posted_tags) == 1
        tag_list = posted_tags[0]
        # run_id and run_iteration must be the NEW rerun values, not "stale-run-uuid" / "999"
        run_id_tags = [t for t in tag_list if t.startswith("run_id:")]
        run_iter_tags = [t for t in tag_list if t.startswith("run_iteration:")]
        assert len(run_id_tags) == 1
        assert run_id_tags[0] != "run_id:stale-run-uuid"
        assert len(run_iter_tags) == 1
        assert run_iter_tags[0] == "run_iteration:1"
        # Original tags are restored — stale values survive after the call returns
        assert exp._experiment._tags.get("run_id") == "stale-run-uuid"
        assert exp._experiment._tags.get("run_iteration") == "999"

    def test_experiment_rerun_for_rerun_persists_summary_evaluators(self, llmobs):
        """_for_rerun() must carry the override summary_evaluators onto the returned clone."""
        run_info = _ExperimentRunInfo(run_interation=0)
        prior_row = {
            "idx": 0,
            "record_id": "rec-1",
            "span_id": "orig-span",
            "trace_id": "orig-trace",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "task",
            "input": {"q": "hi"},
            "output": "hello",
            "expected_output": "hello",
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        prior_result = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = _make_pulled_experiment(
            llmobs,
            exp_id="original-exp-id",
            evaluators=[dummy_evaluator],
            summary_evaluators=[dummy_summary_evaluator],
        )
        exp.result = prior_result

        with (
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_create", return_value=("new-rerun-id", "test-exp-rerun")
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            # Pass a different summary_evaluator as an override
            new_exp = exp.rerun_evaluators(
                evaluators=[dummy_evaluator],
                summary_evaluators=[async_dummy_summary_evaluator],
            )

        # Clone carries the override, not the parent's original
        assert list(new_exp._experiment._summary_evaluators) == [async_dummy_summary_evaluator]
        # Parent is unchanged
        assert list(exp._experiment._summary_evaluators) == [dummy_summary_evaluator]

    def test_experiment_rerun_does_not_mutate_source_experiment(self, llmobs, test_dataset_one_record):
        """rerun_evaluators() must not mutate the source experiment's fields at all.

        Snapshots id/name/tags/task/summary_evaluators/remote_evaluator_names before the
        call, and asserts they are identical after — including under task= override.
        """
        run_info = run_info_with_stable_id(0)
        prior_row = {
            "idx": 0,
            "record_id": "rec-1",
            "span_id": "orig-span",
            "trace_id": "orig-trace",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"q": "hi"},
            "output": "hello",
            "expected_output": "hello",
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [prior_row])
        prior_result = {"summary_evaluations": {}, "rows": [prior_row], "runs": [prior_run]}

        exp = llmobs.experiment("test_experiment", dummy_task, test_dataset_one_record, [dummy_evaluator])
        exp.result = prior_result
        exp._experiment._id = "original-exp-id"
        exp._experiment._project_id = "mock-project-id"

        before_id = exp._experiment._id
        before_name = exp._experiment.name
        before_tags = dict(exp._experiment._tags)
        before_task = exp._experiment._task
        before_task_accepts_metadata = exp._experiment._task_accepts_metadata
        before_summary_evs = list(exp._experiment._summary_evaluators)
        before_remote_names = set(exp._experiment._remote_evaluator_names)

        def alt_task(input_data, config):
            return {"answer": "alt"}

        with (
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_create", return_value=("new-rerun-id", "test-exp-rerun")
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            exp.rerun_evaluators(evaluators=[dummy_evaluator], task=alt_task)

        assert exp._experiment._id == before_id
        assert exp._experiment.name == before_name
        assert exp._experiment._tags == before_tags
        assert exp._experiment._task is before_task
        assert exp._experiment._task_accepts_metadata == before_task_accepts_metadata
        assert list(exp._experiment._summary_evaluators) == before_summary_evs
        assert set(exp._experiment._remote_evaluator_names) == before_remote_names

    def test_experiment_rerun_retry_without_task_raises(self, llmobs):
        """rerun_evaluators(missing_task_strategy='retry') raises ValueError when no task is provided."""
        run_info = _ExperimentRunInfo(run_interation=0)
        failed_row = {
            "idx": 0,
            "record_id": "r0",
            "span_id": "s0",
            "trace_id": "t0",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"q": "What?"},
            "output": None,
            "expected_output": {"answer": "42"},
            "evaluations": {},
            "metadata": {},
            "error": {"message": "task failed", "type": "ValueError", "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [failed_row])
        prior_result = {"summary_evaluations": {}, "rows": [failed_row], "runs": [prior_run]}

        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        exp.result = prior_result

        # Precondition is validated before any backend call, so experiment_create
        # must NOT be invoked — otherwise we'd leave an orphan child experiment.
        with (
            mock.patch.object(
                llmobs._instance._dne_client,
                "experiment_create",
                return_value=("new-rerun-id", "test-rerun"),
            ) as mock_create,
            pytest.raises(ValueError, match="Cannot retry failed rows without a task"),
        ):
            exp.rerun_evaluators(evaluators=[dummy_evaluator], missing_task_strategy="retry")
        assert mock_create.call_count == 0

    def test_experiment_rerun_retry_with_task_retries_failed_rows(self, llmobs):
        """rerun_evaluators(task=..., missing_task_strategy='retry') re-executes failed rows via the provided task."""
        run_info = _ExperimentRunInfo(run_interation=0)
        good_row = {
            "idx": 0,
            "record_id": "r0",
            "span_id": "abc",
            "trace_id": "def",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"q": "good"},
            "output": {"answer": "yes"},
            "expected_output": {"answer": "yes"},
            "evaluations": {},
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
        failed_row = {
            "idx": 1,
            "record_id": "r1",
            "span_id": "xyz",
            "trace_id": "uvw",
            "timestamp": MOCK_TIMESTAMP_NS,
            "duration": 500_000_000,
            "span_name": "my_task",
            "input": {"q": "bad"},
            "output": None,
            "expected_output": {"answer": "no"},
            "evaluations": {},
            "metadata": {},
            "error": {"message": "task failed", "type": "ValueError", "stack": None},
        }
        prior_run = ExperimentRun(run_info, {}, [good_row, failed_row])
        prior_result = {"summary_evaluations": {}, "rows": [good_row, failed_row], "runs": [prior_run]}

        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        exp.result = prior_result

        with (
            mock.patch.object(
                llmobs._instance._dne_client,
                "experiment_create",
                return_value=("new-rerun-id", "test-exp-rerun"),
            ),
            mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post"),
        ):
            new_result = exp.rerun_evaluators(
                evaluators=[dummy_evaluator],
                task=dummy_task,
                missing_task_strategy="retry",
            )

        # Both the successful row (span copy) and the retried row should appear
        assert len(new_result.result["runs"][0].rows) == 2
        # Task is not permanently attached to the pulled experiment
        assert exp._experiment._task is None


@pytest.mark.parametrize(
    "dd_site,expected_base",
    [
        # Bare domains needing app. prefix
        ("datadoghq.com", "https://app.datadoghq.com"),
        ("datadoghq.eu", "https://app.datadoghq.eu"),
        ("ddog-gov.com", "https://app.ddog-gov.com"),
        # Staging: hardcoded dd. prefix
        ("datad0g.com", "https://dd.datad0g.com"),
        # Subdomain sites: DD_SITE already contains the subdomain, no prefix added
        ("dd.datad0g.com", "https://dd.datad0g.com"),
        ("us3.datadoghq.com", "https://us3.datadoghq.com"),
        ("us5.datadoghq.com", "https://us5.datadoghq.com"),
        ("ap1.datadoghq.com", "https://ap1.datadoghq.com"),
    ],
)
def test_experiment_url_sites(dd_site, expected_base):
    from ddtrace.llmobs._experiment import _get_base_url

    with override_global_config(dict(_dd_site=dd_site)):
        assert _get_base_url() == expected_base


def test_experiment_span_written_to_experiment_scope(llmobs, llmobs_events, test_dataset_one_record_w_metadata):
    test_dataset_one_record_w_metadata._records[0]["canonical_id"] = "some-id"
    """Assert that the experiment span includes expected output field and includes the experiment scope."""
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record_w_metadata,
        [dummy_evaluator],
        config={"temperature": 0.7},
    )
    exp._experiment._id = "1234567890"
    asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(llmobs_events) == 1
    event = llmobs_events[0]
    assert event["name"] == "dummy_task"
    for key in ("span_id", "trace_id", "parent_id", "start_ns", "duration", "metrics"):
        assert event[key] == mock.ANY
    assert event["status"] == "ok"
    assert event["meta"]["input"] == {"prompt": "What is the capital of France?"}
    assert event["meta"]["output"] == {"prompt": "What is the capital of France?"}
    assert event["meta"]["expected_output"] == {"answer": "Paris"}
    assert event["meta"]["metadata"] == {"difficulty": "easy"}
    assert f"dataset_name:{test_dataset_one_record_w_metadata.name}" in event["tags"]
    assert f"project_name:{TEST_PROJECT_NAME}" in event["tags"]
    assert "experiment_name:test_experiment" in event["tags"]
    assert f"dataset_id:{test_dataset_one_record_w_metadata._id}" in event["tags"]
    assert "dataset_record_id:{}".format(test_dataset_one_record_w_metadata._records[0]["record_id"]) in event["tags"]
    assert (
        "dataset_record_canonical_id:{}".format(test_dataset_one_record_w_metadata._records[0]["canonical_id"])
        in event["tags"]
    )
    assert "experiment_id:1234567890" in event["tags"]
    assert f"run_id:{DUMMY_EXPERIMENT_FIRST_RUN_ID}" in event["tags"]
    assert "run_iteration:1" in event["tags"]
    assert f"ddtrace.version:{ddtrace.__version__}" in event["tags"]
    assert event["_dd"]["scope"] == "experiments"
    assert event["config"] == {"temperature": 0.7}


def test_experiment_span_multi_run_tags(llmobs, llmobs_events, test_dataset_one_record_w_metadata):
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record_w_metadata,
        [dummy_evaluator],
        config={"temperature": 0.7},
    )
    exp._experiment._id = "1234567890"
    for i in range(2):
        asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(i), raise_errors=False))
        assert len(llmobs_events) == i + 1
        event = llmobs_events[i]
        assert event["name"] == "dummy_task"
        for key in (
            "span_id",
            "trace_id",
            "parent_id",
            "start_ns",
            "duration",
            "metrics",
        ):
            assert event[key] == mock.ANY
        assert event["status"] == "ok"
        assert event["meta"]["input"] == {"prompt": "What is the capital of France?"}
        assert event["meta"]["output"] == {"prompt": "What is the capital of France?"}
        assert event["meta"]["expected_output"] == {"answer": "Paris"}
        assert event["meta"]["metadata"] == {"difficulty": "easy"}
        assert f"dataset_name:{test_dataset_one_record_w_metadata.name}" in event["tags"]
        assert f"project_name:{TEST_PROJECT_NAME}" in event["tags"]
        assert "experiment_name:test_experiment" in event["tags"]
        assert f"dataset_id:{test_dataset_one_record_w_metadata._id}" in event["tags"]
        assert (
            "dataset_record_id:{}".format(test_dataset_one_record_w_metadata._records[0]["record_id"]) in event["tags"]
        )
        assert "experiment_id:1234567890" in event["tags"]
        assert f"run_id:{DUMMY_EXPERIMENT_FIRST_RUN_ID}" in event["tags"]
        assert f"run_iteration:{i + 1}" in event["tags"]
        assert f"ddtrace.version:{ddtrace.__version__}" in event["tags"]
        assert event["_dd"]["scope"] == "experiments"
        assert event["config"] == {"temperature": 0.7}


def test_experiment_span_no_config_omits_field(llmobs, llmobs_events, test_dataset_one_record_w_metadata):
    """Assert that the config field is omitted from the span event when no config is provided."""
    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record_w_metadata,
        [dummy_evaluator],
    )
    exp._experiment._id = "1234567890"
    asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    assert len(llmobs_events) == 1
    event = llmobs_events[0]
    assert "config" not in event


def test_evaluators_run_with_jobs_parameter(llmobs, test_dataset_one_record):
    """Test that evaluators can run with jobs > 1."""

    def eval_1(input_data, output_data, expected_output):
        return 1

    def eval_2(input_data, output_data, expected_output):
        return 2

    def eval_3(input_data, output_data, expected_output):
        return 3

    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [eval_1, eval_2, eval_3],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))

    # Run with jobs=3 - should complete successfully
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False, jobs=3))

    assert len(eval_results) == 1
    assert eval_results[0]["evaluations"]["eval_1"]["value"] == 1
    assert eval_results[0]["evaluations"]["eval_1"]["error"] is None
    assert eval_results[0]["evaluations"]["eval_2"]["value"] == 2
    assert eval_results[0]["evaluations"]["eval_2"]["error"] is None
    assert eval_results[0]["evaluations"]["eval_3"]["value"] == 3
    assert eval_results[0]["evaluations"]["eval_3"]["error"] is None


def test_evaluators_with_errors_concurrent(llmobs, test_dataset_one_record):
    """Test that errors in one evaluator don't block others when running concurrently."""

    def failing_evaluator(input_data, output_data, expected_output):
        raise ValueError("Test error")

    def successful_evaluator(input_data, output_data, expected_output):
        return 100

    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [failing_evaluator, successful_evaluator],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))

    # Run with jobs=2 - failing evaluator shouldn't block the successful one
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False, jobs=2))

    assert len(eval_results) == 1
    evals_dict = eval_results[0]["evaluations"]

    # Failing evaluator has error
    assert evals_dict["failing_evaluator"]["error"] is not None
    assert "Test error" in evals_dict["failing_evaluator"]["error"]["message"]
    assert evals_dict["failing_evaluator"]["value"] is None

    # Successful evaluator completed
    assert evals_dict["successful_evaluator"]["value"] == 100
    assert evals_dict["successful_evaluator"]["error"] is None


def test_summary_evaluators_run_concurrently(llmobs, test_dataset_one_record):
    """Test that summary evaluators can run with jobs > 1."""

    def summary_eval_1(inputs, outputs, expected_outputs, evaluators_results):
        return 10

    def summary_eval_2(inputs, outputs, expected_outputs, evaluators_results):
        return 20

    def summary_eval_3(inputs, outputs, expected_outputs, evaluators_results):
        return 30

    def simple_evaluator(input_data, output_data, expected_output):
        return 1

    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [simple_evaluator],
        summary_evaluators=[summary_eval_1, summary_eval_2, summary_eval_3],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False, jobs=1))

    # Run with jobs=3 - should complete successfully
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False, jobs=3)
    )

    # Verify all summary evaluators completed
    assert len(summary_eval_results) == 3
    summary_evals_dict = {}
    for eval_result in summary_eval_results:
        summary_evals_dict.update(eval_result["evaluations"])

    assert summary_evals_dict["summary_eval_1"]["value"] == 10
    assert summary_evals_dict["summary_eval_1"]["error"] is None
    assert summary_evals_dict["summary_eval_2"]["value"] == 20
    assert summary_evals_dict["summary_eval_2"]["error"] is None
    assert summary_evals_dict["summary_eval_3"]["value"] == 30
    assert summary_evals_dict["summary_eval_3"]["error"] is None


def test_summary_evaluators_with_errors_concurrent(llmobs, test_dataset_one_record):
    """Test that errors in one summary evaluator don't block others when running concurrently."""

    def failing_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
        raise ValueError("Test error")

    def successful_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
        return 100

    def simple_evaluator(input_data, output_data, expected_output):
        return 1

    exp = llmobs.experiment(
        "test_experiment",
        dummy_task,
        test_dataset_one_record,
        [simple_evaluator],
        summary_evaluators=[failing_summary_evaluator, successful_summary_evaluator],
    )
    task_results = asyncio.run(exp._experiment._run_task(1, run=run_info_with_stable_id(0), raise_errors=False))
    eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False, jobs=1))

    # Run with jobs=2 - failing evaluator shouldn't block the successful one
    summary_eval_results = asyncio.run(
        exp._experiment._run_summary_evaluators(task_results, eval_results, raise_errors=False, jobs=2)
    )

    assert len(summary_eval_results) == 2
    summary_evals_dict = {}
    for eval_result in summary_eval_results:
        summary_evals_dict.update(eval_result["evaluations"])

    # Failing evaluator has error
    assert summary_evals_dict["failing_summary_evaluator"]["error"] is not None
    assert "Test error" in summary_evals_dict["failing_summary_evaluator"]["error"]["message"]
    assert summary_evals_dict["failing_summary_evaluator"]["value"] is None

    # Successful evaluator completed
    assert summary_evals_dict["successful_summary_evaluator"]["value"] == 100
    assert summary_evals_dict["successful_summary_evaluator"]["error"] is None


def test_experiment_with_remote_evaluator(llmobs, test_dataset_one_record):
    """Test that RemoteEvaluator integrates with experiment framework."""
    mock_response = {
        "status": "OK",
        "value": 0.9,
        "assessment": "pass",
        "reasoning": "Looks correct",
    }

    with mock.patch.object(llmobs._instance._dne_client, "evaluator_infer", return_value=mock_response):

        def transform(ctx):
            return {
                "span_input": ctx.input_data,
                "span_output": ctx.output_data,
            }

        remote_eval = RemoteEvaluator(
            eval_name="my-eval",
            transform_fn=transform,
        )

        exp = llmobs.experiment(
            "test_experiment_remote",
            dummy_task,
            test_dataset_one_record,
            [remote_eval],
        )

        run_info = run_info_with_stable_id(0)
        task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))

        assert len(eval_results) == 1
        assert "my-eval" in eval_results[0]["evaluations"]
        result = eval_results[0]["evaluations"]["my-eval"]
        assert result["error"] is None

        assert result["value"] == 0.9
        assert result["reasoning"] == "Looks correct"
        assert result["assessment"] == "pass"


def test_experiment_remote_evaluator_error_handling(llmobs, test_dataset_one_record):
    """Test that RemoteEvaluator errors are properly captured."""
    with mock.patch.object(
        llmobs._instance._dne_client,
        "evaluator_infer",
        side_effect=RemoteEvaluatorError(
            "Backend failed",
            status="ERROR",
            backend_error={
                "type": "evaluator_not_found",
                "message": "Evaluator not configured",
                "recommended_resolution": "Configure the evaluator in Datadog",
            },
        ),
    ):
        remote_eval = RemoteEvaluator(
            eval_name="missing-eval",
            transform_fn=lambda ctx: {},
        )

        exp = llmobs.experiment(
            "test_experiment_remote_error",
            dummy_task,
            test_dataset_one_record,
            [remote_eval],
        )

        run_info = run_info_with_stable_id(0)
        task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))

        assert len(eval_results) == 1
        result = eval_results[0]["evaluations"]["missing-eval"]
        assert result["value"] is None
        assert result["error"]["type"] == "evaluator_not_found"
        assert result["error"]["message"] == "Evaluator not configured"


def test_experiment_remote_evaluator_warn_status(llmobs, test_dataset_one_record):
    """Test that RemoteEvaluator WARN status is properly handled as an error."""
    with mock.patch.object(
        llmobs._instance._dne_client,
        "evaluator_infer",
        side_effect=RemoteEvaluatorError(
            "Remote evaluator 'rate-limited-eval' failed: Rate limit exceeded",
            status="WARN",
            backend_error={
                "type": "RATE_LIMIT_EXCEEDED",
                "message": "Rate limit exceeded for OpenAI API",
                "recommended_resolution": "Wait before retrying or increase rate limits",
            },
        ),
    ):
        remote_eval = RemoteEvaluator(
            eval_name="rate-limited-eval",
            transform_fn=lambda ctx: {"input": ctx.input_data},
        )

        exp = llmobs.experiment(
            "test_experiment_remote_warn",
            dummy_task,
            test_dataset_one_record,
            [remote_eval],
        )

        run_info = run_info_with_stable_id(0)
        task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))

        assert len(eval_results) == 1
        result = eval_results[0]["evaluations"]["rate-limited-eval"]
        assert result["value"] is None
        assert result["error"] is not None
        assert result["error"]["type"] == "RATE_LIMIT_EXCEEDED"
        assert result["error"]["message"] == "Rate limit exceeded for OpenAI API"
        assert "rate limits" in result["error"]["recommended_resolution"]


def test_experiment_mixed_local_and_remote_evaluators(llmobs, test_dataset_one_record):
    """Test mixing RemoteEvaluator with local evaluators."""
    mock_response = {"status": "OK", "value": 0.8, "assessment": None, "reasoning": None}

    with mock.patch.object(llmobs._instance._dne_client, "evaluator_infer", return_value=mock_response):
        remote_eval = RemoteEvaluator(
            eval_name="remote-eval",
            transform_fn=lambda ctx: {},
        )

        exp = llmobs.experiment(
            "test_mixed_evaluators",
            dummy_task,
            test_dataset_one_record,
            [dummy_evaluator, remote_eval],
        )

        run_info = run_info_with_stable_id(0)
        task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))

        assert len(eval_results) == 1
        evaluations = eval_results[0]["evaluations"]
        assert "dummy_evaluator" in evaluations
        assert "remote-eval" in evaluations
        assert evaluations["dummy_evaluator"]["value"] == 0
        assert evaluations["remote-eval"]["value"] == 0.8


def test_experiment_remote_evaluator_eval_source_type(llmobs, test_dataset_one_record):
    """Test that RemoteEvaluator metrics get eval_source_type='managed'."""
    mock_response = {"status": "OK", "value": 0.85, "assessment": None, "reasoning": None}

    with mock.patch.object(llmobs._instance._dne_client, "evaluator_infer", return_value=mock_response):
        remote_eval = RemoteEvaluator(eval_name="remote-eval")

        exp = llmobs.experiment(
            "test_eval_source_type",
            dummy_task,
            test_dataset_one_record,
            [dummy_evaluator, remote_eval],
        )

        run_info = run_info_with_stable_id(0)
        task_results = asyncio.run(exp._experiment._run_task(1, run=run_info, raise_errors=False))
        eval_results = asyncio.run(exp._experiment._run_evaluators(task_results, raise_errors=False))
        experiment_run = exp._experiment._merge_results(run_info, task_results, eval_results, [])

        metrics = exp._experiment._generate_metrics_from_exp_results(experiment_run)
        remote_metric = next(m for m in metrics if m["label"] == "remote-eval")
        local_metric = next(m for m in metrics if m["label"] == "dummy_evaluator")

        assert remote_metric.get("eval_source_type") == "managed"
        assert "eval_source_type" not in local_metric


# =============================================================================
# Distributed Experiment Tests
# =============================================================================


# def test_distributed_experiment(llmobs, test_dataset_one_record):
#     """Test that _distributed_experiment creates an experiment with is_distributed=True."""
#     exp = llmobs._distributed_experiment(
#         "test_distributed_experiment",
#         dataset=test_dataset_one_record,
#         description="A distributed experiment",
#         config={"models": ["gpt-4.1"]},
#     )
#     assert exp._is_distributed is True
#     assert exp._task == Experiment._NO_OP_TASK
#     assert exp.name == "test_distributed_experiment"
#     assert exp._description == "A distributed experiment"
#     assert exp._config == {"models": ["gpt-4.1"]}
#     assert exp._id is not None
#     assert exp._run_name is not None
#     assert exp._project_id is not None
#
#     wait_for_backend(10)
#
#     # Verify the experiment exists on the backend
#     fetched = llmobs._instance._dne_client.experiment_get(exp._id)
#     assert fetched._id == exp._id
#     assert fetched._is_distributed is True
#     assert fetched.name == "test_distributed_experiment"
#     assert fetched._project_id == exp._project_id
#
#     # ensure that multiple calls with the same name will not create a new unique experiment
#     exp_repeated = llmobs._distributed_experiment(
#         "test_distributed_experiment",
#         dataset=test_dataset_one_record,
#         description="A distributed experiment",
#         config={"models": ["gpt-4.1"]},
#     )
#     assert exp_repeated._id == exp._id
#     assert exp_repeated._is_distributed is True
#     assert exp_repeated._task == Experiment._NO_OP_TASK
#     assert exp_repeated.name == "test_distributed_experiment"
#     assert exp_repeated._description == "A distributed experiment"
#     assert exp_repeated._config == {"models": ["gpt-4.1"]}
#     assert exp_repeated._id is not None
#     assert exp_repeated._run_name is not None
#     assert exp_repeated._project_id is not None
#
#
# def test_run_for_experiment(llmobs, test_dataset_one_record):
#     """Test _run_for_experiment fetches an experiment by ID, assigns task/evaluators, and runs."""
#     exp = llmobs._distributed_experiment(
#         "test_run_for_experiment",
#         dataset=test_dataset_one_record,
#     )
#     experiment_id = exp._id
#
#     wait_for_backend(10)
#
#     records = [
#         DatasetRecord(
#             input_data={"prompt": "What is the capital of France?"},
#             expected_output={"answer": "Paris"},
#         )
#     ]
#
#     with mock.patch("ddtrace.llmobs._experiment.Experiment._process_record") as mock_process_record:
#         mock_process_record.return_value = {
#             "idx": 0,
#             "span_id": "123",
#             "trace_id": "456",
#             "timestamp": MOCK_TIMESTAMP_NS,
#             "output": {"prompt": "What is the capital of France?"},
#             "metadata": {
#                 "dataset_record_index": 0,
#                 "experiment_name": "test_run_for_experiment",
#                 "dataset_name": "test-dataset-123",
#             },
#             "error": {"message": None, "type": None, "stack": None},
#         }
#         with mock.patch("ddtrace.llmobs._experiment._ExperimentRunInfo") as mock_experiment_run_info:
#             mock_experiment_run_info.return_value = run_info_with_stable_id(0)
#             returned_exp, results = llmobs._run_for_experiment(
#                 experiment_id=experiment_id,
#                 task=dummy_task,
#                 dataset_records=records,
#                 evaluators=[dummy_evaluator],
#             )
#
#     assert returned_exp._id == experiment_id
#     assert returned_exp._is_distributed is True
#     assert returned_exp._task == dummy_task
#     assert returned_exp._evaluators == [dummy_evaluator]
#     assert len(results["runs"]) == 1
#     assert len(results["runs"][0].rows) == 1
#
#
# def test_submit_eval_metric_with_explicit_span(llmobs, test_dataset_one_record):
#     """Test _submit_eval_metric with an explicitly provided span context."""
#     exp = llmobs._distributed_experiment(
#         "test_submit_eval_metric_with_explicit_span",
#         dataset=test_dataset_one_record,
#     )
#
#     wait_for_backend(10)
#
#     with mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post") as mock_eval_post:
#         exp._submit_eval_metric(
#             eval_name="accuracy",
#             eval_value=0.95,
#             span={"span_id": "abc123", "trace_id": "def456"},
#         )
#         mock_eval_post.assert_called_once()
#         eval_metrics = mock_eval_post.call_args[0][1]
#         assert len(eval_metrics) == 1
#         assert eval_metrics[0]["label"] == "accuracy"
#         assert eval_metrics[0]["score_value"] == 0.95
#         assert eval_metrics[0]["span_id"] == "abc123"
#         assert eval_metrics[0]["trace_id"] == "def456"
#         assert eval_metrics[0]["metric_source"] == "custom"
#
#
# def test_submit_eval_metric_summary(llmobs, test_dataset_one_record):
#     """Test _submit_eval_metric for a summary evaluation."""
#     exp = llmobs._distributed_experiment(
#         "test_submit_eval_metric_summary",
#         dataset=test_dataset_one_record,
#     )
#
#     wait_for_backend(10)
#
#     with mock.patch.object(llmobs._instance._dne_client, "experiment_eval_post") as mock_eval_post:
#         exp._submit_eval_metric(
#             eval_name="overall_quality",
#             eval_value=42,
#             is_summary_eval=True,
#         )
#         eval_metrics = mock_eval_post.call_args[0][1]
#         assert eval_metrics[0]["metric_source"] == "summary"
#         assert eval_metrics[0]["span_id"] == ""
#         assert eval_metrics[0]["trace_id"] == ""
#
#
# def test_submit_eval_metric_raises_when_not_distributed(llmobs, test_dataset_one_record):
#     """Test _submit_eval_metric raises when experiment is not distributed."""
#     exp = llmobs.experiment(
#         "test_experiment",
#         dummy_task,
#         test_dataset_one_record,
#         [dummy_evaluator],
#     )
#     with pytest.raises(ValueError, match="this method is only used for distributed experiments"):
#         exp._experiment._submit_eval_metric(eval_name="test", eval_value=1.0)
#
#
# def test_submit_eval_metric_raises_on_invalid_span(llmobs, test_dataset_one_record):
#     """Test _submit_eval_metric raises on invalid span format."""
#     exp = llmobs._distributed_experiment(
#         "test_submit_eval_metric_raises_on_invalid_span",
#         dataset=test_dataset_one_record,
#     )
#     with pytest.raises(TypeError, match="`span` must be a dictionary"):
#         exp._submit_eval_metric(eval_name="test", eval_value=1.0, span="not-a-dict")
#
#     with pytest.raises(TypeError, match="`span` must be a dictionary"):
#         exp._submit_eval_metric(eval_name="test", eval_value=1.0, span={"span_id": "abc"})
#
#
# def test_submit_eval_metric_raises_when_no_span_available(llmobs, test_dataset_one_record):
#     """Test _submit_eval_metric raises when no span is provided and experiment_span is None."""
#     exp = llmobs._distributed_experiment(
#         "test_submit_eval_metric_raises_when_no_span_available",
#         dataset=test_dataset_one_record,
#     )
#     with pytest.raises(TypeError, match="unexpected state, must supply span or must run the experiment first"):
#         exp._submit_eval_metric(eval_name="test", eval_value=1.0)


# =============================================================================
# AsyncExperiment Tests
# =============================================================================


async def async_dummy_task(input_data, config):
    """Async version of dummy_task."""
    return input_data


async def async_faulty_task(input_data, config):
    """Async version of faulty_task."""
    raise ValueError("This is an async test error")


async def async_dummy_evaluator(input_data, output_data, expected_output):
    """Async version of dummy_evaluator."""
    return int(output_data == expected_output)


async def async_dummy_evaluator_multi(input_data, output_data, expected_output):
    """Async multi-value evaluator."""
    return MultiEvaluatorResult(
        {
            "precision": EvaluatorResult(value=0.9, reasoning="async match"),
            "recall": 0.7,
        }
    )


async def async_faulty_evaluator(input_data, output_data, expected_output):
    """Async faulty evaluator."""
    raise ValueError("This is an async test error in evaluator")


async def async_dummy_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
    """Async version of dummy_summary_evaluator."""
    return len(inputs) + len(outputs) + len(expected_outputs) + len(evaluators_results.get("async_dummy_evaluator", []))


async def async_faulty_summary_evaluator(inputs, outputs, expected_outputs, evaluators_results):
    """Async faulty summary evaluator."""
    raise ValueError("This is an async test error in a summary evaluator")


async def deep_eval_async_task_pass(input_data, config):
    return input_data.get("value", "")


async def deep_eval_async_task_fail(input_data, config):
    return {"answer": "London"}


if DEEPEVAL_AVAILABLE:

    class SimpleDeepEvalMetricForTest(BaseMetric):
        """Minimal DeepEval metric for tests: scores 1.0 when actual equals expected, else 0.0."""

        def __init__(self, name="SimpleDeepEvalMetricForTest", async_mode=False, **kwargs):
            super().__init__(**kwargs)
            self._name = name
            self.async_mode = async_mode

        @property
        def name(self):
            return self._name

        def measure(self, test_case: LLMTestCase) -> float:
            passed = test_case.actual_output == test_case.expected_output
            self.score = 1.0 if passed else 0.0
            self.reason = "Match" if passed else "Mismatch"
            self.success = passed
            return self.score

        async def a_measure(self, test_case: LLMTestCase) -> float:
            passed = test_case.actual_output == test_case.expected_output
            self.score = 1.0 if passed else 0.0
            self.reason = "Match" if passed else "Mismatch"
            self.success = passed
            return self.score


# --- Factory method validation tests ---


def test_async_experiment_invalid_task_not_async_raises(llmobs, test_dataset_one_record):
    """Test that async_experiment raises TypeError if task is not async."""
    with pytest.raises(TypeError, match="task must be an async function"):
        llmobs.async_experiment(
            "test_experiment",
            dummy_task,
            test_dataset_one_record,
            [async_dummy_evaluator],
        )


def test_async_experiment_invalid_task_type_raises(llmobs, test_dataset_one_record):
    """Test that async_experiment raises TypeError if task is not callable."""
    with pytest.raises(TypeError, match="task must be a callable function."):
        llmobs.async_experiment("test_experiment", 123, test_dataset_one_record, [async_dummy_evaluator])


def test_async_experiment_invalid_task_signature_raises(llmobs, test_dataset_one_record):
    """Test that async_experiment raises TypeError if task has wrong signature."""
    with pytest.raises(TypeError, match="Task function must have 'input_data' and 'config' parameters."):

        async def my_async_task(not_input):
            pass

        llmobs.async_experiment(
            "test_experiment",
            my_async_task,
            test_dataset_one_record,
            [async_dummy_evaluator],
        )


def test_async_experiment_invalid_dataset_raises(llmobs):
    """Test that async_experiment raises TypeError if dataset is not a Dataset."""
    with pytest.raises(TypeError, match="Dataset must be an LLMObs Dataset object."):
        llmobs.async_experiment("test_experiment", async_dummy_task, 123, [async_dummy_evaluator])


def test_async_experiment_invalid_evaluators_type_raises(llmobs, test_dataset_one_record):
    """Test that async_experiment raises TypeError if evaluators is empty or invalid."""
    with pytest.raises(
        TypeError,
        match="Evaluators must be a list of callable functions, BaseEvaluator, or BaseAsyncEvaluator",
    ):
        llmobs.async_experiment("test_experiment", async_dummy_task, test_dataset_one_record, [])
    with pytest.raises(
        TypeError,
        match="Evaluator 123 must be callable or an instance of BaseEvaluator",
    ):
        llmobs.async_experiment("test_experiment", async_dummy_task, test_dataset_one_record, [123])


def test_async_experiment_invalid_evaluator_signature_raises(llmobs, test_dataset_one_record):
    """Test that async_experiment raises TypeError if evaluator has wrong signature."""
    # Use a pattern that matches regardless of parameter order (since it's derived from a set)
    expected_err = "Evaluator function must have parameters ('input_data', 'output_data', 'expected_output')."
    with pytest.raises(TypeError, match=re.escape(expected_err)):

        async def my_async_evaluator_missing_expected_output(input_data, output_data):
            pass

        llmobs.async_experiment(
            "test_experiment",
            async_dummy_task,
            test_dataset_one_record,
            [my_async_evaluator_missing_expected_output],
        )


def test_async_experiment_accepts_sync_evaluators(llmobs, test_dataset_one_record):
    """Test that async_experiment accepts sync evaluators."""
    # Should not raise - sync evaluators are allowed in async experiments
    exp = llmobs.async_experiment(
        "test_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],  # sync evaluator
    )
    assert exp.name == "test_experiment"


def test_async_experiment_accepts_mixed_evaluators(llmobs, test_dataset_one_record):
    """Test that async_experiment accepts both sync and async evaluators."""
    exp = llmobs.async_experiment(
        "test_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [dummy_evaluator, async_dummy_evaluator],  # mixed
    )
    assert exp.name == "test_experiment"
    assert len(exp._evaluators) == 2


# --- AsyncExperiment init tests ---


def test_async_experiment_init(llmobs, test_dataset_one_record):
    """Test AsyncExperiment initialization."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
        description="async lorem ipsum",
    )
    assert exp.name == "test_async_experiment"
    assert exp._task == async_dummy_task
    assert exp._dataset == test_dataset_one_record
    assert exp._evaluators == [async_dummy_evaluator]
    assert exp._project_name == "test-project-clean"
    assert exp._description == "async lorem ipsum"
    assert exp._project_id is None
    assert exp._run_name is None
    assert exp._id is None


# --- AsyncExperiment _run_task tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "What is the capital of France?"},
                expected_output={"answer": "Paris"},
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "What is the capital of Canada?"},
                expected_output={"answer": "Ottawa"},
            ),
        ]
    ],
)
async def test_async_experiment_run_task(llmobs, test_dataset, test_dataset_records):
    """Test AsyncExperiment._run_task with async task."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset,
        [async_dummy_evaluator],
        config={"models": ["gpt-4.1"]},
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 2
    # Results may be in any order due to async execution
    outputs = [r["output"] for r in task_results]
    assert {"prompt": "What is the capital of France?"} in outputs
    assert {"prompt": "What is the capital of Canada?"} in outputs


@pytest.mark.asyncio
async def test_async_experiment_run_task_error(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_task with async task that raises."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_faulty_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    assert task_results[0]["output"] is None
    assert task_results[0]["error"]["message"] == "This is an async test error"
    assert task_results[0]["error"]["type"] == "builtins.ValueError"
    assert task_results[0]["error"]["stack"] is not None


@pytest.mark.asyncio
async def test_async_experiment_run_task_error_raises(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_task with raise_errors=True."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_faulty_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
    )
    with pytest.raises(
        RuntimeError,
        match=re.compile(
            "Error on record 0: This is an async test error\n.*ValueError.*",
            flags=re.DOTALL,
        ),
    ):
        await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=True)


# --- AsyncExperiment _run_evaluators tests ---


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_async(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with async evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"async_dummy_evaluator": {"value": False, "error": None}},
    }


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_multi_value(llmobs, test_dataset_one_record):
    """AsyncExperiment._run_evaluators with an async MultiEvaluatorResult evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator_multi],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {
            "async_dummy_evaluator_multi-precision": {
                "value": 0.9,
                "error": None,
                "reasoning": "async match",
            },
            "async_dummy_evaluator_multi-recall": {"value": 0.7, "error": None},
        },
    }


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_sync(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with sync evaluator (run via to_thread)."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],  # sync evaluator
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_evaluator": {"value": False, "error": None}},
    }


@pytest.mark.skipif(not DEEPEVAL_AVAILABLE, reason="deepeval requires Python 3.10+")
@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_deep_eval(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with a DeepEval (BaseMetric) evaluator."""
    deep_eval_metric = SimpleDeepEvalMetricForTest(name="simple_deep_eval", async_mode=True)
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [deep_eval_metric],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    assert "simple_deep_eval" in eval_results[0]["evaluations"]
    result = eval_results[0]["evaluations"]["simple_deep_eval"]
    assert result["error"] is None
    assert result["value"] == 0.0  # async_dummy_task returns input_data != expected_output
    assert result["reasoning"] == "Mismatch"
    assert result["assessment"] == "fail"


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_mixed(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with mixed sync and async evaluators."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [dummy_evaluator, async_dummy_evaluator],  # mixed
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    assert "dummy_evaluator" in eval_results[0]["evaluations"]
    assert "async_dummy_evaluator" in eval_results[0]["evaluations"]
    assert eval_results[0]["evaluations"]["dummy_evaluator"]["value"] == 0
    assert eval_results[0]["evaluations"]["async_dummy_evaluator"]["value"] == 0


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_error(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with async faulty evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_faulty_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    assert eval_results[0] == {
        "idx": 0,
        "evaluations": {"async_faulty_evaluator": {"value": None, "error": mock.ANY, "status": "ERROR"}},
    }
    err = eval_results[0]["evaluations"]["async_faulty_evaluator"]["error"]
    assert err["message"] == "This is an async test error in evaluator"
    assert err["type"] == "ValueError"
    assert err["stack"] is not None


@pytest.mark.asyncio
async def test_async_experiment_run_evaluators_error_raises(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_evaluators with raise_errors=True."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_faulty_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    with pytest.raises(RuntimeError, match="Evaluator async_faulty_evaluator failed on row 0"):
        await exp._run_evaluators(task_results, raise_errors=True)


# --- AsyncExperiment _run_summary_evaluators tests ---


@pytest.mark.asyncio
async def test_async_experiment_run_summary_evaluators_async(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_summary_evaluators with async summary evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
        summary_evaluators=[async_dummy_summary_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    summary_eval_results = await exp._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    assert len(summary_eval_results) == 1
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {"async_dummy_summary_evaluator": {"value": 4, "error": None}},
    }


@pytest.mark.asyncio
async def test_async_experiment_run_summary_evaluators_sync(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_summary_evaluators with sync summary evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [dummy_evaluator],  # sync evaluator
        summary_evaluators=[dummy_summary_evaluator],  # sync summary evaluator
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    assert len(eval_results) == 1
    summary_eval_results = await exp._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    assert len(summary_eval_results) == 1
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {"dummy_summary_evaluator": {"value": 4, "error": None}},
    }


@pytest.mark.asyncio
async def test_async_experiment_run_summary_evaluators_error(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_summary_evaluators with async faulty summary evaluator."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
        summary_evaluators=[async_faulty_summary_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    assert len(task_results) == 1
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    summary_eval_results = await exp._run_summary_evaluators(task_results, eval_results, raise_errors=False)
    assert summary_eval_results[0] == {
        "idx": 0,
        "evaluations": {"async_faulty_summary_evaluator": {"value": None, "error": mock.ANY}},
    }
    err = summary_eval_results[0]["evaluations"]["async_faulty_summary_evaluator"]["error"]
    assert err["message"] == "This is an async test error in a summary evaluator"
    assert err["type"] == "ValueError"
    assert err["stack"] is not None


@pytest.mark.asyncio
async def test_async_experiment_run_summary_evaluators_error_raises(llmobs, test_dataset_one_record):
    """Test AsyncExperiment._run_summary_evaluators with raise_errors=True."""
    exp = llmobs.async_experiment(
        "test_async_experiment",
        async_dummy_task,
        test_dataset_one_record,
        [async_dummy_evaluator],
        summary_evaluators=[async_faulty_summary_evaluator],
    )
    task_results = await exp._run_task(10, run=run_info_with_stable_id(0), raise_errors=False)
    eval_results = await exp._run_evaluators(task_results, raise_errors=False)
    with pytest.raises(RuntimeError, match="Summary evaluator async_faulty_summary_evaluator failed"):
        await exp._run_summary_evaluators(task_results, eval_results, raise_errors=True)


# --- AsyncExperiment.run() integration tests ---


@pytest.mark.asyncio
async def test_async_experiment_run(llmobs, test_dataset_one_record):
    """Test AsyncExperiment.run() integration."""
    with mock_async_process_record():
        exp = llmobs.async_experiment(
            "test_async_experiment",
            async_dummy_task,
            test_dataset_one_record,
            [async_dummy_evaluator],
        )
        exp._tags = {"ddtrace.version": "1.2.3"}
        exp_results = await exp.run()

    assert len(exp_results.get("summary_evaluations")) == 0
    assert len(exp_results.get("rows")) == 1
    assert len(exp_results.get("runs")) == 1
    assert len(exp_results.get("runs")[0].summary_evaluations) == 0
    assert len(exp_results.get("runs")[0].rows) == 1
    exp_result = exp_results.get("rows")[0]
    assert exp_result["idx"] == 0
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}
    assert exp.url == f"https://app.datadoghq.com/llm/experiments/{exp._id}"


@pytest.mark.asyncio
async def test_async_experiment_run_with_summary(llmobs, test_dataset_one_record):
    """Test AsyncExperiment.run() with summary evaluators."""
    with mock_async_process_record():
        exp = llmobs.async_experiment(
            "test_async_experiment",
            async_dummy_task,
            test_dataset_one_record,
            [async_dummy_evaluator],
            summary_evaluators=[async_dummy_summary_evaluator],
        )
        exp._tags = {"ddtrace.version": "1.2.3"}
        exp_results = await exp.run()

    assert len(exp_results["summary_evaluations"]) == 1
    summary_eval = exp_results["summary_evaluations"]["async_dummy_summary_evaluator"]
    assert summary_eval["value"] == 4
    assert summary_eval["error"] is None
    assert len(exp_results["rows"]) == 1
    exp_result = exp_results["rows"][0]
    assert exp_result["idx"] == 0
    assert exp_result["input"] == {"prompt": "What is the capital of France?"}
    assert exp_result["output"] == {"prompt": "What is the capital of France?"}
    assert exp_result["expected_output"] == {"answer": "Paris"}


@pytest.mark.asyncio
async def test_async_experiment_run_with_mixed_evaluators(llmobs, test_dataset_one_record):
    """Test AsyncExperiment.run() with mixed sync and async evaluators."""
    with mock_async_process_record():
        exp = llmobs.async_experiment(
            "test_async_experiment",
            async_dummy_task,
            test_dataset_one_record,
            [dummy_evaluator, async_dummy_evaluator],  # mixed
            summary_evaluators=[
                dummy_summary_evaluator,
                async_dummy_summary_evaluator,
            ],  # mixed
        )
        exp._tags = {"ddtrace.version": "1.2.3"}
        exp_results = await exp.run()

    assert len(exp_results["rows"]) == 1
    exp_result = exp_results["rows"][0]
    # Both sync and async evaluators should have run
    assert "dummy_evaluator" in exp_result["evaluations"]
    assert "async_dummy_evaluator" in exp_result["evaluations"]
    # Both sync and async summary evaluators should have run
    assert "dummy_summary_evaluator" in exp_results["summary_evaluations"]
    assert "async_dummy_summary_evaluator" in exp_results["summary_evaluations"]


if DEEPEVAL_AVAILABLE:

    class SimpleDeepEvalMetric(BaseMetric):
        """Minimal DeepEval metric for tests: scores 1.0 when actual equals expected, else 0.0."""

        def __init__(self, name="SimpleDeepEvalMetric", **kwargs):
            super().__init__(**kwargs)
            self._name = name

        @property
        def name(self):
            return self._name

        def measure(self, test_case: LLMTestCase) -> float:
            passed = test_case.actual_output == test_case.expected_output
            self.score = 1.0 if passed else 0.0
            self.reason = "Match" if passed else "Mismatch"
            self.success = bool(self.score)
            return self.score

        async def a_measure(self, test_case: LLMTestCase) -> float:
            passed = test_case.actual_output == test_case.expected_output
            self.score = 1.0 if passed else 0.0
            self.reason = "Match" if passed else "Mismatch"
            self.success = bool(self.score)
            return self.score


@pytest.mark.skipif(not DEEPEVAL_AVAILABLE, reason="deepeval requires Python 3.10+")
@pytest.mark.asyncio
async def test_experiment_run_with_deep_eval_evaluator(llmobs):
    """Run an async experiment with a DeepEval evaluator and assert it completes with correct results."""
    dataset = Dataset(
        name="test_dataset",
        project={"name": "test_project", "_id": "proj_123"},
        dataset_id="ds_123",
        records=[
            {
                "record_id": "rec_1",
                "input_data": {"value": {"prompt": "What is the capital of France?"}},
                "expected_output": {"prompt": "What is the capital of France?"},
                "metadata": {},
            }
        ],
        description="Test dataset",
        latest_version=1,
        version=1,
        _dne_client=None,
    )

    deep_eval_metric = SimpleDeepEvalMetric(name="simple_deep_eval")

    with mock_async_process_record():
        exp = llmobs.async_experiment(
            "test_experiment",
            deep_eval_async_task_pass,
            dataset,
            [deep_eval_metric],
        )
        run_info = run_info_with_stable_id(0)
        task_results = await exp._run_task(1, run=run_info, raise_errors=False)
        assert len(task_results) == 1
        eval_results = await exp._run_evaluators(task_results, raise_errors=False)
        assert len(eval_results) == 1
        assert "simple_deep_eval" in eval_results[0]["evaluations"]
        result = eval_results[0]["evaluations"]["simple_deep_eval"]
        assert result["error"] is None
        assert result["value"] == 1.0
        assert result["reasoning"] == "Match"
        assert result["assessment"] == "pass"


@pytest.mark.skipif(not DEEPEVAL_AVAILABLE, reason="deepeval requires Python 3.10+")
@pytest.mark.asyncio
async def test_experiment_run_with_deep_eval_evaluator_fail(llmobs):
    """DeepEval evaluator scores 0 when actual_output != expected_output in async experiment."""
    dataset = Dataset(
        name="test_dataset",
        project={"name": "test_project", "_id": "proj_123"},
        dataset_id="ds_123",
        records=[
            {
                "record_id": "rec_1",
                "input_data": {"value": {"prompt": "What is the capital of France?"}},
                "expected_output": "test",
                "metadata": {},
            }
        ],
        description="Test dataset",
        latest_version=1,
        version=1,
        _dne_client=None,
    )

    deep_eval_metric = SimpleDeepEvalMetric(name="simple_deep_eval")
    with mock_async_process_record():
        exp = llmobs.async_experiment(
            "test_experiment",
            deep_eval_async_task_fail,
            dataset,
            [deep_eval_metric],
        )
        run_info = run_info_with_stable_id(0)
        task_results = await exp._run_task(1, run=run_info, raise_errors=False)
        assert len(task_results) == 1
        eval_results = await exp._run_evaluators(task_results, raise_errors=False)
        assert len(eval_results) == 1
        assert "simple_deep_eval" in eval_results[0]["evaluations"]
        result = eval_results[0]["evaluations"]["simple_deep_eval"]
        assert result["value"] == 0.0
        assert result["reasoning"] == "Mismatch"
        assert result["assessment"] == "fail"


# --- Tag operations unit tests ---


def _make_dataset_with_records(records):
    """Helper to create a Dataset with mock client for unit testing tag operations."""
    mock_client = MagicMock()
    project = {"name": "test-project", "_id": "proj-123"}
    dataset_records = []
    for i, r in enumerate(records):
        dr = {
            "input_data": r.get("input_data", {}),
            "expected_output": r.get("expected_output"),
            "metadata": r.get("metadata", {}),
            "tags": r.get("tags", []),
            "record_id": r.get("record_id", f"rec-{i}"),
            "canonical_id": None,
        }
        dataset_records.append(dr)
    return Dataset(
        name="test-ds",
        project=project,
        dataset_id="ds-123",
        records=dataset_records,
        description="test",
        latest_version=1,
        version=1,
        _dne_client=mock_client,
    )


def test_dataset_add_tags_updates_local_state():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.add_tags(0, ["priority:high", "team:ml"])
    assert ds[0]["tags"] == ["env:prod", "priority:high", "team:ml"]


def test_dataset_remove_tags_updates_local_state():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod", "priority:high", "team:ml"]},
        ]
    )
    ds.remove_tags(0, ["priority:high"])
    assert ds[0]["tags"] == ["env:prod", "team:ml"]


def test_dataset_replace_tags_updates_local_state():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod", "priority:high"]},
        ]
    )
    ds.replace_tags(0, ["env:staging", "version:2"])
    assert ds[0]["tags"] == ["env:staging", "version:2"]


def test_dataset_replace_tags_with_empty_list():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.replace_tags(0, [])
    assert ds[0]["tags"] == []


def test_dataset_add_tags_creates_pending_operations():
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": []},
        ]
    )
    ds.add_tags(0, ["env:prod"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(add=["env:prod"])
    assert "rec-0" in ds._updated_record_ids_to_new_fields


def test_dataset_remove_tags_creates_pending_operations():
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.remove_tags(0, ["env:prod"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(remove=["env:prod"])


def test_dataset_replace_tags_creates_pending_operations():
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.replace_tags(0, ["env:staging"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging"])


def test_dataset_accumulate_add_then_remove_cancels():
    """Adding and then removing the same tag should cancel out."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": []},
        ]
    )
    ds.add_tags(0, ["env:prod"])
    ds.remove_tags(0, ["env:prod"])
    # Should have no operations left
    ops = ds._pending_tag_operations["rec-0"]
    assert "add" not in ops
    assert "remove" not in ops


def test_dataset_accumulate_remove_then_add_cancels():
    """Removing and then adding the same tag should cancel out."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.remove_tags(0, ["env:prod"])
    ds.add_tags(0, ["env:prod"])
    ops = ds._pending_tag_operations["rec-0"]
    assert "add" not in ops
    assert "remove" not in ops


def test_dataset_accumulate_replace_overrides_add_remove():
    """Replace should override any prior add/remove operations."""
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.add_tags(0, ["priority:high"])
    ds.remove_tags(0, ["env:prod"])
    ds.replace_tags(0, ["env:staging"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging"])


def test_dataset_accumulate_add_after_replace_folds_into_replace():
    """After a replace, adds should fold into the replace list."""
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.replace_tags(0, ["env:staging"])
    ds.add_tags(0, ["priority:high"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging", "priority:high"])


def test_dataset_accumulate_remove_after_replace_folds_into_replace():
    """After a replace, removes should fold into the replace list."""
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.replace_tags(0, ["env:staging", "priority:high"])
    ds.remove_tags(0, ["priority:high"])
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging"])


def test_dataset_tag_operations_on_new_record_modifies_directly():
    """For appended-but-not-pushed records, tags should be modified directly, not via tag operations."""
    ds = _make_dataset_with_records([])
    ds.append({"input_data": {"prompt": "hello"}, "expected_output": None, "metadata": {}, "tags": ["env:prod"]})
    ds.add_tags(0, ["priority:high"])
    assert ds[0]["tags"] == ["env:prod", "priority:high"]
    # Should NOT create pending tag operations for new records
    assert len(ds._pending_tag_operations) == 0

    ds.remove_tags(0, ["env:prod"])
    assert ds[0]["tags"] == ["priority:high"]
    assert len(ds._pending_tag_operations) == 0

    ds.replace_tags(0, ["env:staging"])
    assert ds[0]["tags"] == ["env:staging"]
    assert len(ds._pending_tag_operations) == 0


def test_dataset_update_with_tags_delegates_to_replace_tags():
    """Passing tags in update() should trigger replace_tags."""
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.update(0, {"tags": ["env:staging", "version:2"]})
    assert ds[0]["tags"] == ["env:staging", "version:2"]
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging", "version:2"])


def test_dataset_update_with_tags_and_other_fields():
    """update() with both tags and other fields should handle both."""
    from ddtrace.llmobs._experiment import _TagOperations

    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.update(0, {"input_data": {"prompt": "world"}, "tags": ["env:staging"]})
    assert ds[0]["tags"] == ["env:staging"]
    assert ds[0]["input_data"] == {"prompt": "world"}
    assert ds._pending_tag_operations["rec-0"] == _TagOperations(replace=["env:staging"])


def test_dataset_update_with_only_tags():
    """update() with only tags should not raise."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds.update(0, {"tags": ["env:staging"]})
    assert ds[0]["tags"] == ["env:staging"]


def test_dataset_delete_cleans_up_tag_operations():
    """Deleting a record should remove its pending tag operations."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
            {"input_data": {"prompt": "world"}, "tags": []},
        ]
    )
    ds.add_tags(0, ["priority:high"])
    assert "rec-0" in ds._pending_tag_operations
    ds.delete(0)
    assert "rec-0" not in ds._pending_tag_operations


def test_dataset_push_injects_tag_operations():
    """Push should inject tag operations into update records and clear state."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    ds._dne_client.dataset_batch_update.return_value = (2, [], [])

    ds.add_tags(0, ["priority:high"])
    ds._push()

    # Verify that dataset_batch_update was called with tag_operations in the update records
    call_args = ds._dne_client.dataset_batch_update.call_args
    update_records = call_args.kwargs["update_records"]
    assert len(update_records) == 1
    assert "tag_operations" in update_records[0]
    assert update_records[0]["tag_operations"]["add"] == ["priority:high"]

    # State should be cleared after push
    assert ds._pending_tag_operations == {}
    assert ds._updated_record_ids_to_new_fields == {}


def test_dataset_push_clears_tag_operations_on_success():
    """After a successful push, _pending_tag_operations should be empty."""
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": []},
        ]
    )
    ds._dne_client.dataset_batch_update.return_value = (2, [], [])

    ds.replace_tags(0, ["env:staging"])
    assert len(ds._pending_tag_operations) == 1
    ds._push()
    assert len(ds._pending_tag_operations) == 0


def test_get_record_json_serializes_tag_operations():
    """_get_record_json should serialize tag_operations with replace→set mapping."""
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "rec-1",
        "input_data": {"prompt": "hello"},
        "tag_operations": {"add": ["env:prod"], "replace": ["version:2"]},
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=True)
    assert result["id"] == "rec-1"
    assert "tag_operations" in result
    assert result["tag_operations"]["add"] == ["env:prod"]
    assert result["tag_operations"]["set"] == ["version:2"]
    assert "replace" not in result["tag_operations"]


def test_get_record_json_no_tag_operations_for_insert():
    """_get_record_json should NOT include tag_operations for insert records."""
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "local-uuid",
        "input_data": {"prompt": "hello"},
        "expected_output": None,
        "metadata": {},
        "tags": ["env:prod"],
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=False)
    assert "tag_operations" not in result
    assert result["tags"] == ["env:prod"]
    assert result["id"] == "local-uuid"


def test_get_record_json_update_without_tag_operations():
    """_get_record_json should not include tag_operations when absent."""
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "rec-1",
        "input_data": {"prompt": "hello"},
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=True)
    assert result["id"] == "rec-1"
    assert "tag_operations" not in result


# --- Tag validation tests ---


def test_dataset_add_tags_rejects_malformed_tag():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    with pytest.raises(ValueError, match="Tag 'bad' is malformed"):
        ds.add_tags(0, ["bad"])


def test_dataset_remove_tags_rejects_malformed_tag():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    with pytest.raises(ValueError, match="Tag 'notag' is malformed"):
        ds.remove_tags(0, ["notag"])


def test_dataset_replace_tags_rejects_malformed_tag():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    with pytest.raises(ValueError, match="Tag 'oops' is malformed"):
        ds.replace_tags(0, ["oops"])


def test_dataset_append_rejects_malformed_tag():
    ds = _make_dataset_with_records([])
    with pytest.raises(ValueError, match="Tag 'invalid' is malformed"):
        ds.append({"input_data": {"prompt": "hello"}, "tags": ["invalid"]})


def test_dataset_add_tags_rejects_non_list():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        ds.add_tags(0, "env:staging")


def test_dataset_add_tags_rejects_non_string_element():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    with pytest.raises(TypeError, match="Each tag must be a string"):
        ds.add_tags(0, [123])


def test_dataset_append_accepts_valid_tags():
    ds = _make_dataset_with_records([])
    ds.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod", "team:ml"]})
    assert len(ds) == 1
    assert ds[0]["tags"] == ["env:prod", "team:ml"]


def test_dataset_append_without_tags_succeeds():
    ds = _make_dataset_with_records([])
    ds.append({"input_data": {"prompt": "hello"}})
    assert len(ds) == 1


# --- Size estimation includes tag operations ---


def test_estimate_delta_size_includes_tag_operations():
    ds = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hello"}, "tags": ["env:prod"]},
        ]
    )
    size_before = ds._estimate_delta_size()
    ds.add_tags(0, ["priority:high"])
    size_after = ds._estimate_delta_size()
    assert size_after > size_before


# --- extend tests ---


def test_ds_extend_valid_tags(llmobs, test_dataset):
    test_dataset.extend(
        [
            {"input_data": {"prompt": "a"}, "tags": ["env:prod"]},
            {"input_data": {"prompt": "b"}, "tags": ["env:staging", "team:ml"]},
        ]
    )
    assert len(test_dataset) == 2
    assert test_dataset[0]["tags"] == ["env:prod"]
    assert test_dataset[1]["tags"] == ["env:staging", "team:ml"]


def test_ds_extend_bad_tag(llmobs, test_dataset):
    """extend delegates to append; a malformed tag in any record should raise."""
    with pytest.raises(ValueError, match="Tag 'bad' is malformed"):
        test_dataset.extend(
            [
                {"input_data": {"prompt": "a"}, "tags": ["env:prod"]},
                {"input_data": {"prompt": "b"}, "tags": ["bad"]},
            ]
        )
    # First record was appended before the second raised
    assert len(test_dataset) == 1


def test_ds_extend_non_list_tags(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        test_dataset.extend([{"input_data": {"prompt": "a"}, "tags": "env:prod"}])


def test_ds_extend_non_str_tag(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Each tag must be a string"):
        test_dataset.extend([{"input_data": {"prompt": "a"}, "tags": [42]}])


def test_ds_extend_no_tags(llmobs, test_dataset):
    test_dataset.extend(
        [
            {"input_data": {"prompt": "a"}},
            {"input_data": {"prompt": "b"}},
        ]
    )
    assert len(test_dataset) == 2


def test_ds_extend_tracks_new(llmobs, test_dataset):
    """Records added via extend should be tracked in _new_records_by_record_id."""
    test_dataset.extend(
        [
            {"input_data": {"prompt": "a"}, "tags": ["env:prod"]},
            {"input_data": {"prompt": "b"}, "tags": ["env:staging"]},
        ]
    )
    assert len(test_dataset._new_records_by_record_id) == 2


# --- append tag behavior tests ---


def test_ds_append_stores_tags(llmobs, test_dataset):
    """Tags passed to append should be stored on the record and in _new_records_by_record_id."""
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod", "version:1"]})
    record_id = test_dataset[0]["record_id"]
    assert test_dataset._new_records_by_record_id[record_id]["tags"] == ["env:prod", "version:1"]


def test_ds_append_empty_tags(llmobs, test_dataset):
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": []})
    assert len(test_dataset) == 1
    assert test_dataset[0]["tags"] == []


def test_ds_append_non_list_tags(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        test_dataset.append({"input_data": {"prompt": "hello"}, "tags": "env:prod"})


def test_ds_append_non_str_tag(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Each tag must be a string"):
        test_dataset.append({"input_data": {"prompt": "hello"}, "tags": [True]})


# --- Additional tag validation tests (remove_tags, replace_tags, update type checks) ---


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_rm_tags_non_list(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        test_dataset.remove_tags(0, "env:prod")


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_rm_tags_non_str(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Each tag must be a string"):
        test_dataset.remove_tags(0, [None])


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_repl_tags_non_list(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        test_dataset.replace_tags(0, "env:staging")


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_repl_tags_non_str(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Each tag must be a string"):
        test_dataset.replace_tags(0, [3.14])


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_update_bad_tags(llmobs, test_dataset):
    """update() delegates tags to replace_tags, which validates."""
    with pytest.raises(ValueError, match="Tag 'nope' is malformed"):
        test_dataset.update(0, {"tags": ["nope"]})


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_update_non_list_tags(llmobs, test_dataset):
    with pytest.raises(TypeError, match="Tags must be a list of strings"):
        test_dataset.update(0, {"tags": "env:staging"})


# --- Tag operation edge cases ---


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_add_tags_dedup(llmobs, test_dataset):
    """Adding a tag that already exists should not create a duplicate."""
    test_dataset.add_tags(0, ["env:prod", "team:ml"])
    assert test_dataset[0]["tags"] == ["env:prod", "team:ml"]


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            )
        ]
    ],
)
def test_ds_rm_tags_noop(llmobs, test_dataset):
    """Removing a tag that doesn't exist should not error."""
    test_dataset.remove_tags(0, ["team:ml"])
    assert test_dataset[0]["tags"] == ["env:prod"]


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=[],
            )
        ]
    ],
)
def test_ds_add_tags_empty(llmobs, test_dataset):
    test_dataset.add_tags(0, ["env:prod"])
    assert test_dataset[0]["tags"] == ["env:prod"]


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod", "team:ml"],
            )
        ]
    ],
)
def test_ds_rm_all_tags(llmobs, test_dataset):
    test_dataset.remove_tags(0, ["env:prod", "team:ml"])
    assert test_dataset[0]["tags"] == []


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "a"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "b"},
                expected_output=None,
                metadata={},
                tags=["env:staging"],
            ),
        ]
    ],
)
def test_ds_tag_ops_multi_rec(llmobs, test_dataset):
    """Tag operations on different records should be tracked independently."""
    from ddtrace.llmobs._experiment import _TagOperations

    rec0_id = test_dataset[0]["record_id"]
    rec1_id = test_dataset[1]["record_id"]
    test_dataset.add_tags(0, ["priority:high"])
    test_dataset.remove_tags(1, ["env:staging"])
    assert test_dataset._pending_tag_operations[rec0_id] == _TagOperations(add=["priority:high"])
    assert test_dataset._pending_tag_operations[rec1_id] == _TagOperations(remove=["env:staging"])
    assert test_dataset[0]["tags"] == ["env:prod", "priority:high"]
    assert test_dataset[1]["tags"] == []


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=[],
                record_id="",
                canonical_id=None,
            )
        ]
    ],
)
def test_ds_repl_tags_empty(llmobs, test_dataset):
    test_dataset.replace_tags(0, ["env:staging"])
    assert test_dataset[0]["tags"] == ["env:staging"]


def test_ds_add_tags_new_dedup(llmobs, test_dataset):
    """Adding a tag to a new (unpushed) record that already has it should not duplicate."""
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod"]})
    test_dataset.add_tags(0, ["env:prod"])
    assert test_dataset[0]["tags"] == ["env:prod"]


def test_ds_rm_tags_new_rec(llmobs, test_dataset):
    """Removing tags from a new (unpushed) record should modify directly."""
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod", "team:ml"]})
    test_dataset.remove_tags(0, ["team:ml"])
    assert test_dataset[0]["tags"] == ["env:prod"]
    assert len(test_dataset._pending_tag_operations) == 0


def test_ds_repl_tags_new_rec(llmobs, test_dataset):
    """Replacing tags on a new (unpushed) record should modify directly."""
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod"]})
    test_dataset.replace_tags(0, ["env:staging", "version:2"])
    assert test_dataset[0]["tags"] == ["env:staging", "version:2"]
    assert len(test_dataset._pending_tag_operations) == 0


# --- update with tags on new records ---


def test_ds_update_tags_new_rec(llmobs, test_dataset):
    """update() with tags on a new (appended, not pushed) record should modify directly."""
    test_dataset.append({"input_data": {"prompt": "hello"}, "tags": ["env:prod"]})
    test_dataset.update(0, {"tags": ["env:staging"]})
    assert test_dataset[0]["tags"] == ["env:staging"]
    assert len(test_dataset._pending_tag_operations) == 0


# --- Writer serialization additional tests ---


def test_get_record_json_serializes_remove_only():
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "rec-1",
        "input_data": {"prompt": "hello"},
        "tag_operations": {"remove": ["env:prod"]},
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=True)
    assert result["tag_operations"] == {"remove": ["env:prod"]}
    assert "add" not in result["tag_operations"]
    assert "set" not in result["tag_operations"]


def test_get_record_json_serializes_add_only():
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "rec-1",
        "input_data": {"prompt": "hello"},
        "tag_operations": {"add": ["env:prod", "team:ml"]},
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=True)
    assert result["tag_operations"] == {"add": ["env:prod", "team:ml"]}


# --- Push integration with tag operations ---


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
                record_id="",
                canonical_id=None,
            )
        ]
    ],
)
def test_ds_push_replace_tags(llmobs, test_dataset):
    """Push with replace tag operations should serialize replace as 'set' in the update records."""
    test_dataset.replace_tags(0, ["env:staging"])
    test_dataset.push()
    wait_for_backend()

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert set(ds[0]["tags"]) == {"env:staging"}


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod", "team:ml"],
                record_id="",
                canonical_id=None,
            )
        ]
    ],
)
def test_ds_push_remove_tags(llmobs, test_dataset):
    test_dataset.remove_tags(0, ["team:ml"])
    test_dataset.push()
    wait_for_backend()

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert set(ds[0]["tags"]) == {"env:prod"}


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "hello"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
                record_id="",
                canonical_id=None,
            )
        ]
    ],
)
def test_ds_push_mixed_update(llmobs, test_dataset):
    """Push with both tag operations and field updates on the same record."""
    test_dataset.update(0, {"input_data": {"prompt": "world"}, "tags": ["env:staging"]})
    test_dataset.push()
    wait_for_backend()

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert ds[0]["input_data"] == {"prompt": "world"}
    assert set(ds[0]["tags"]) == {"env:staging"}


@pytest.mark.parametrize(
    "test_dataset_records",
    [
        [
            DatasetRecordNew(
                id="record-id-1",
                input_data={"prompt": "a"},
                expected_output=None,
                metadata={},
                tags=["env:prod"],
                record_id="",
                canonical_id=None,
            ),
            DatasetRecordNew(
                id="record-id-2",
                input_data={"prompt": "b"},
                expected_output=None,
                metadata={},
                tags=["env:staging"],
                record_id="",
                canonical_id=None,
            ),
        ]
    ],
)
def test_ds_push_multi_tag_ops(llmobs, test_dataset):
    """Push with tag operations on multiple records."""
    test_dataset.add_tags(0, ["priority:high"])
    test_dataset.remove_tags(1, ["env:staging"])
    test_dataset.push()
    wait_for_backend()

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    tags_by_input = {ds[i]["input_data"]["prompt"]: set(ds[i]["tags"]) for i in range(len(ds))}
    assert tags_by_input["a"] == {"env:prod", "priority:high"}
    assert tags_by_input["b"] == set()


def test_ds_push_new_with_tags(llmobs, test_dataset):
    """New records carry tags directly; they should NOT have tag_operations."""
    test_dataset.append({"id": "record-id-1", "input_data": {"prompt": "hello"}, "tags": ["env:prod"]})
    test_dataset.push()
    wait_for_backend()

    ds = llmobs.pull_dataset(dataset_name=test_dataset.name)
    assert len(ds) == 1
    assert set(ds[0]["tags"]) == {"env:prod"}


# ===========================================================================
# SyncExperiment.as_dataframe() — multi-run tests
# ===========================================================================


def _make_row(idx=0, question="Q?", output="A", expected="A", eval_value=True):
    return {
        "idx": idx,
        "record_id": None,
        "span_id": f"span{idx}",
        "trace_id": f"trace{idx}",
        "timestamp": 0,
        "input": {"question": question},
        "output": output,
        "expected_output": expected,
        "evaluations": {"exact_match": {"value": eval_value, "error": None}},
        "metadata": {},
        "error": {"message": None, "type": None, "stack": None},
    }


def _make_sync_experiment_with_result(runs_rows: list) -> SyncExperiment:
    """Build a SyncExperiment with a pre-populated result — no backend calls needed."""
    exp = mock.MagicMock(spec=SyncExperiment)
    exp.result = None

    # Bind the real as_dataframe method to the mock instance
    exp.as_dataframe = SyncExperiment.as_dataframe.__get__(exp, SyncExperiment)

    run_objects = []
    for i, rows in enumerate(runs_rows):
        run_info = _ExperimentRunInfo(i)
        run_objects.append(ExperimentRun(run_info, {}, rows))

    exp.result = {
        "runs": run_objects,
        "rows": run_objects[0].rows if run_objects else [],
        "summary_evaluations": {},
    }
    return exp


def test_experiment_as_dataframe_single_run():
    """as_dataframe() with one run returns rows labelled with run_id and run_iteration=1."""
    pytest.importorskip("pandas")
    rows = [_make_row(0, "What is 2+2?", "4", "4"), _make_row(1, "Capital of France?", "Paris", "Paris")]
    exp = _make_sync_experiment_with_result([rows])

    df = exp.as_dataframe()

    assert len(df) == 2
    assert ("run_id", "") in df.columns
    assert ("run_iteration", "") in df.columns
    assert list(df[("run_iteration", "")]) == [1, 1]
    assert all(df[("run_id", "")].str.len() > 0)


def test_experiment_as_dataframe_multi_run():
    """as_dataframe() with N runs stacks all rows and labels them by run_iteration."""
    pytest.importorskip("pandas")
    rows_run1 = [_make_row(0, "Q1?", "A1", "A1", True), _make_row(1, "Q2?", "A2", "A2", True)]
    rows_run2 = [_make_row(0, "Q1?", "A1", "A1", True), _make_row(1, "Q2?", "A3", "A2", False)]
    rows_run3 = [_make_row(0, "Q1?", "A1", "A1", True), _make_row(1, "Q2?", "A2", "A2", True)]
    exp = _make_sync_experiment_with_result([rows_run1, rows_run2, rows_run3])

    df = exp.as_dataframe()

    assert len(df) == 6
    assert list(df[("run_iteration", "")]) == [1, 1, 2, 2, 3, 3]
    run_ids = df[("run_id", "")].tolist()
    assert run_ids[0] == run_ids[1]  # same run
    assert run_ids[2] == run_ids[3]  # same run
    assert run_ids[0] != run_ids[2]  # different runs


def test_experiment_as_dataframe_raises_without_result():
    """as_dataframe() raises ValueError if self.result is None."""
    pytest.importorskip("pandas")
    exp = mock.MagicMock(spec=SyncExperiment)
    exp.result = None
    exp.as_dataframe = SyncExperiment.as_dataframe.__get__(exp, SyncExperiment)

    with pytest.raises(ValueError, match="No result found"):
        exp.as_dataframe()


def test_experiment_as_dataframe_preserves_per_run_columns():
    """as_dataframe() preserves all columns produced by ExperimentRun.as_dataframe()."""
    pytest.importorskip("pandas")
    rows = [_make_row(0, "Capital of France?", "Paris", "Paris", True)]
    exp = _make_sync_experiment_with_result([rows])

    df = exp.as_dataframe()

    assert ("input", "question") in df.columns
    assert ("output", "") in df.columns
    assert ("expected_output", "") in df.columns
    assert ("evaluations", "exact_match") in df.columns
    assert ("span_id", "") in df.columns
    assert ("trace_id", "") in df.columns
    assert ("error", "") in df.columns
    assert df[("input", "question")].iloc[0] == "Capital of France?"
    assert df[("output", "")].iloc[0] == "Paris"


def test_experiment_as_dataframe_no_pandas(monkeypatch):
    """as_dataframe() raises ImportError when pandas is not available."""
    import sys

    rows = [_make_row()]
    exp = _make_sync_experiment_with_result([rows])

    monkeypatch.setitem(sys.modules, "pandas", None)
    with pytest.raises(ImportError, match="pandas is required"):
        exp.as_dataframe()


# ===========================================================================
# ExperimentRun.as_dataframe() tests
# ===========================================================================


def _make_experiment_run(rows):
    """Build a minimal ExperimentRun for dataframe tests without hitting the backend."""
    run_info = _ExperimentRunInfo(0)
    return ExperimentRun(run_info, {}, rows)


def test_experiment_run_as_dataframe_basic():
    rows = [
        {
            "idx": 0,
            "record_id": None,
            "span_id": "span1",
            "trace_id": "trace1",
            "timestamp": 0,
            "input": {"question": "What is 2+2?"},
            "output": "4",
            "expected_output": "4",
            "evaluations": {},
            "metadata": {"difficulty": "easy"},
            "error": {"message": None, "type": None, "stack": None},
        }
    ]
    run = _make_experiment_run(rows)
    pytest.importorskip("pandas")
    df = run.as_dataframe()

    assert ("input", "question") in df.columns
    assert ("output", "") in df.columns
    assert ("expected_output", "") in df.columns
    assert ("metadata", "difficulty") in df.columns
    assert ("span_id", "") in df.columns
    assert ("trace_id", "") in df.columns
    assert ("error", "") in df.columns
    assert df[("input", "question")].iloc[0] == "What is 2+2?"
    assert df[("output", "")].iloc[0] == "4"
    assert df[("metadata", "difficulty")].iloc[0] == "easy"


def test_experiment_run_as_dataframe_with_evaluations():
    rows = [
        {
            "idx": 0,
            "record_id": None,
            "span_id": "span1",
            "trace_id": "trace1",
            "timestamp": 0,
            "input": {"question": "Capital of France?"},
            "output": "Paris",
            "expected_output": {"answer": "Paris"},
            "evaluations": {
                "exact_match": {"value": True, "error": None},
                "score": {"value": 0.9, "type": "score", "reasoning": "close", "assessment": "pass"},
            },
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
    ]
    run = _make_experiment_run(rows)
    pytest.importorskip("pandas")
    df = run.as_dataframe()

    assert ("evaluations", "exact_match") in df.columns
    assert ("evaluations", "score") in df.columns
    assert ("expected_output", "answer") in df.columns
    assert df[("evaluations", "exact_match")].iloc[0] == {"value": True, "error": None}
    assert df[("evaluations", "score")].iloc[0]["value"] == 0.9
    assert df[("expected_output", "answer")].iloc[0] == "Paris"


def test_experiment_run_as_dataframe_scalar_expected_output():
    rows = [
        {
            "idx": 0,
            "record_id": None,
            "span_id": "s",
            "trace_id": "t",
            "timestamp": 0,
            "input": "hello",
            "output": "world",
            "expected_output": "world",
            "evaluations": {},
            "metadata": {},
            "error": None,
        }
    ]
    run = _make_experiment_run(rows)
    pytest.importorskip("pandas")
    df = run.as_dataframe()

    assert ("input", "") in df.columns
    assert ("expected_output", "") in df.columns
    assert df[("input", "")].iloc[0] == "hello"
    assert df[("expected_output", "")].iloc[0] == "world"


def test_experiment_run_as_dataframe_dict_output():
    """output dict is flattened into sub-columns just like input/expected_output."""
    rows = [
        {
            "idx": 0,
            "record_id": None,
            "span_id": "s",
            "trace_id": "t",
            "timestamp": 0,
            "input": {"question": "What is 2+2?"},
            "output": {"answer": "4", "confidence": 0.99},
            "expected_output": {"answer": "4"},
            "evaluations": {},
            "metadata": {},
            "error": None,
        }
    ]
    run = _make_experiment_run(rows)
    pytest.importorskip("pandas")
    df = run.as_dataframe()

    assert ("output", "answer") in df.columns
    assert ("output", "confidence") in df.columns
    assert ("output", "") not in df.columns
    assert df[("output", "answer")].iloc[0] == "4"
    assert df[("output", "confidence")].iloc[0] == 0.99


def test_experiment_run_as_dataframe_no_pandas(monkeypatch):
    import sys

    rows = [
        {
            "idx": 0,
            "record_id": None,
            "span_id": "s",
            "trace_id": "t",
            "timestamp": 0,
            "input": {},
            "output": None,
            "expected_output": None,
            "evaluations": {},
            "metadata": {},
            "error": None,
        }
    ]
    run = _make_experiment_run(rows)

    # Simulate pandas not being installed
    monkeypatch.setitem(sys.modules, "pandas", None)
    with pytest.raises(ImportError, match="pandas is required"):
        run.as_dataframe()


# --- User-defined record ID unit tests ---


def test_get_record_json_falls_back_to_record_id_on_insert():
    """_get_record_json should use the local record_id as id when user supplies no id."""
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "local-uuid",
        "input_data": {"prompt": "hello"},
        "expected_output": None,
        "metadata": {},
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=False)
    assert result["id"] == "local-uuid"


def test_get_record_json_user_id_not_included_on_update():
    """_get_record_json should not add user 'id' on update (id comes from record_id)."""
    from ddtrace.llmobs._writer import LLMObsExperimentsClient

    record = {
        "record_id": "rec-abc",
        "input_data": {"prompt": "hello"},
        "id": "my-custom-id",
    }
    result = LLMObsExperimentsClient._get_record_json(record, is_update=True)
    # On update, 'id' should be the record_id (backend ID), not the user-supplied id
    assert result["id"] == "rec-abc"


def test_dataset_csv_missing_id_column(llmobs):
    """create_dataset_from_csv should raise ValueError when id_column is not in the CSV header."""
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset.csv")
    with pytest.raises(
        ValueError,
        match=re.escape("ID column 'nonexistent_id' not found in CSV header"),
    ):
        llmobs.create_dataset_from_csv(
            csv_path=csv_path,
            dataset_name="test-dataset-id-col-missing",
            input_data_columns=["in0", "in1"],
            id_column="nonexistent_id",
        )


def test_dataset_csv(llmobs, tmp_csv_file_for_upload):
    """create_dataset_from_csv with id_column should populate 'id' field on each record."""
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset.csv")
    dataset_id = None
    with mock.patch(
        "ddtrace.llmobs._writer.tempfile.NamedTemporaryFile",
        return_value=tmp_csv_file_for_upload,
    ):
        try:
            dataset = llmobs.create_dataset_from_csv(
                csv_path=csv_path,
                dataset_name="test-dataset-with-id-col",
                description="A dataset with user-supplied IDs",
                input_data_columns=["in0", "in1"],
                expected_output_columns=["out0"],
                id_column="record_id",
            )
            dataset_id = dataset._id
            assert len(dataset) == 2
            assert dataset[0]["record_id"] == "user-id-0"
            assert dataset[1]["record_id"] == "user-id-1"
        finally:
            if dataset_id:
                llmobs._delete_dataset(dataset_id=dataset_id)


def test_dataset_csv_pipe_separated(llmobs, tmp_csv_file_for_upload):
    """create_dataset_from_csv with a pipe-delimited CSV and id_column."""
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset_pipe_separated.csv")
    dataset_id = None
    with mock.patch(
        "ddtrace.llmobs._writer.tempfile.NamedTemporaryFile",
        return_value=tmp_csv_file_for_upload,
    ):
        try:
            dataset = llmobs.create_dataset_from_csv(
                csv_path=csv_path,
                dataset_name="test-dataset-good-csv-pipe",
                description="A good pipe separated csv dataset",
                input_data_columns=["in0", "in1", "in2"],
                expected_output_columns=["out0", "out1"],
                metadata_columns=["m0"],
                csv_delimiter="|",
                id_column="record_id",
            )
            assert dataset.project.get("name") == TEST_PROJECT_NAME
            assert dataset.project.get("_id")
            dataset_id = dataset._id
            assert len(dataset) == 2
            assert dataset[0]["record_id"] == "pipe-rec-0"
            assert dataset[1]["record_id"] == "pipe-rec-1"
            assert dataset[0]["input_data"] == {"in0": "r0v1", "in1": "r0v2", "in2": "r0v3"}
            assert dataset[1]["input_data"] == {"in0": "r1v1", "in1": "r1v2", "in2": "r1v3"}
            assert dataset[0]["expected_output"] == {"out0": "r0v4", "out1": "r0v5"}
            assert dataset[1]["expected_output"] == {"out0": "r1v4", "out1": "r1v5"}
            assert dataset[0]["metadata"] == {"m0": "r0v6"}
            assert dataset[1]["metadata"] == {"m0": "r1v6"}
        finally:
            if dataset_id:
                llmobs._delete_dataset(dataset_id=dataset_id)


def test_csv_dataset_as_dataframe(llmobs, tmp_csv_file_for_upload):
    """create_dataset_from_csv result should expose records as a pandas DataFrame."""
    test_path = os.path.dirname(__file__)
    csv_path = os.path.join(test_path, "static_files/good_dataset.csv")
    dataset_id = None
    with mock.patch(
        "ddtrace.llmobs._writer.tempfile.NamedTemporaryFile",
        return_value=tmp_csv_file_for_upload,
    ):
        try:
            dataset = llmobs.create_dataset_from_csv(
                csv_path=csv_path,
                dataset_name="test-dataset-good-csv",
                description="A good csv dataset",
                input_data_columns=["in0", "in1"],
                expected_output_columns=["out0"],
                id_column="record_id",
            )
            dataset_id = dataset._id
            assert len(dataset) == 2
            assert dataset[0]["record_id"] == "user-id-0"
            assert dataset[1]["record_id"] == "user-id-1"

            df = dataset.as_dataframe()
            assert len(df.columns) == 4
            assert sorted(df.columns) == [
                ("expected_output", "out0"),
                ("input_data", "in0"),
                ("input_data", "in1"),
                ("tags", ""),
            ]
        finally:
            if dataset_id:
                llmobs._delete_dataset(dataset_id=dataset_id)


def test_prepare_summary_evaluator_data_handles_none_metadata():
    """Records with metadata=None (e.g. from API returning null) must not crash data prep."""
    dataset = _make_dataset_with_records(
        [
            {"input_data": {"prompt": "hi"}, "expected_output": "hello", "metadata": None},
        ]
    )
    exp = Experiment(
        name="test",
        task=dummy_task,
        dataset=dataset,
        evaluators=[dummy_evaluator],
        project_name="test-project",
        summary_evaluators=[dummy_summary_evaluator],
    )
    task_results = [
        {
            "idx": 0,
            "span_id": "1",
            "trace_id": "1",
            "timestamp": 0,
            "output": "hello",
            "metadata": {},
            "error": {"message": None, "type": None, "stack": None},
        }
    ]
    eval_results = [{"idx": 0, "evaluations": {"dummy_evaluator": {"value": True, "error": None}}}]
    _, _, _, metadata_list, _ = exp._prepare_summary_evaluator_data(task_results, eval_results)
    assert metadata_list == [{"experiment_config": {}}]


class TestParseExperimentResult:
    def test_parse_experiment_result_new_format(self):
        """_parse_experiment_result correctly extracts all fields from the JSON:API single-object format."""
        response = {
            "data": {
                "id": "328ee888-f8b4-4338-966e-1ec58d4f2f00",
                "type": "experiment_events",
                "attributes": {
                    "spans": [
                        {
                            "duration": 798_832_000,
                            "eval_metrics": [
                                {
                                    "timestamp_ms": 1776188906109,
                                    "metric_type": "boolean",
                                    "label": "exact_match",
                                    "boolean_value": True,
                                }
                            ],
                            "meta": {
                                "error": {},
                                "input": {"question": "What is the capital of China?"},
                                "output": "Beijing",
                                "expected_output": "Beijing",
                                "metadata": {"difficulty": "easy"},
                            },
                            "name": "generate_capital",
                            "span_id": "18038324847088772928",
                            "start_ns": 1776188906109254000,
                            "status": "ok",
                            "tags": [
                                "dataset_record_id:5dc422e6efd7435daef344390aaab33d",
                                "experiment_id:328ee888-f8b4-4338-966e-1ec58d4f2f00",
                            ],
                            "trace_id": "trace-abc",
                        },
                        {
                            "duration": 836_075_000,
                            "eval_metrics": [],
                            "meta": {
                                "error": {},
                                "input": {"question": "Which city is the capital of Canada?"},
                                "output": "Ottawa",
                                "expected_output": "Ottawa",
                                "metadata": {},
                            },
                            "name": "generate_capital",
                            "span_id": "14723195948267668179",
                            "start_ns": 1776188906107593000,
                            "status": "ok",
                            "tags": [
                                "dataset_record_id:0087dc9f23c94d82b3afc08a3db8268b",
                            ],
                            "trace_id": "trace-def",
                        },
                    ],
                    "summary_metrics": [],
                },
            }
        }

        result = _parse_experiment_result(response)
        rows = result["runs"][0].rows
        assert len(rows) == 2

        row0 = rows[0]
        assert row0["span_id"] == "18038324847088772928"
        assert row0["trace_id"] == "trace-abc"
        assert row0["timestamp"] == 1776188906109254000
        assert row0["duration"] == 798_832_000
        assert row0["span_name"] == "generate_capital"
        assert row0["input"] == {"question": "What is the capital of China?"}
        assert row0["output"] == "Beijing"
        assert row0["expected_output"] == "Beijing"
        assert row0["metadata"] == {"difficulty": "easy"}
        assert row0["record_id"] == "5dc422e6efd7435daef344390aaab33d"
        assert row0["error"] == {"type": None, "message": None, "stack": None}
        assert "exact_match" in row0["evaluations"]
        assert row0["evaluations"]["exact_match"]["value"] is True
        assert row0["evaluations"]["exact_match"]["type"] == "boolean"

        row1 = rows[1]
        assert row1["span_id"] == "14723195948267668179"
        assert row1["duration"] == 836_075_000
        assert row1["span_name"] == "generate_capital"
        assert row1["record_id"] == "0087dc9f23c94d82b3afc08a3db8268b"
        assert row1["evaluations"] == {}

    def test_parse_experiment_result_all_metric_types(self):
        """_parse_experiment_result correctly reads score, boolean, categorical, and json metric values."""

        def _span(span_id, eval_metrics):
            return {
                "span_id": span_id,
                "trace_id": "trace-x",
                "name": "task",
                "start_ns": 0,
                "duration": 1,
                "meta": {"input": {}, "output": "out", "expected_output": None, "metadata": {}, "error": {}},
                "tags": [],
                "eval_metrics": eval_metrics,
            }

        response = {
            "data": {
                "id": "exp-1",
                "type": "experiment_events",
                "attributes": {
                    "spans": [
                        _span(
                            "s1",
                            [
                                {
                                    "label": "score_metric",
                                    "metric_type": "score",
                                    "score_value": 0.95,
                                    "higher_is_better": True,
                                },
                                {"label": "bool_metric", "metric_type": "boolean", "boolean_value": False},
                                {"label": "cat_metric", "metric_type": "categorical", "categorical_value": "good"},
                                {"label": "json_metric", "metric_type": "json", "json_value": {"k": "v"}},
                            ],
                        )
                    ],
                    "summary_metrics": [],
                },
            }
        }

        result = _parse_experiment_result(response)
        evals = result["runs"][0].rows[0]["evaluations"]
        assert evals["score_metric"] == {
            "value": 0.95,
            "higher_is_better": True,
            "type": "score",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }
        assert evals["bool_metric"] == {
            "value": False,
            "type": "boolean",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }
        assert evals["cat_metric"] == {
            "value": "good",
            "type": "categorical",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }
        assert evals["json_metric"] == {
            "value": {"k": "v"},
            "type": "json",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }

    def test_parse_experiment_result_summary_metrics(self):
        """_parse_experiment_result populates summary_evaluations from attributes.summary_metrics."""
        response = {
            "data": {
                "id": "exp-1",
                "type": "experiment_events",
                "attributes": {
                    "spans": [],
                    "summary_metrics": [
                        {
                            "label": "overall_score",
                            "metric_type": "score",
                            "score_value": 0.88,
                            "higher_is_better": False,
                        },
                        {"label": "overall_pass", "metric_type": "boolean", "boolean_value": True},
                        {"label": "quality", "metric_type": "categorical", "categorical_value": "high"},
                    ],
                },
            }
        }

        result = _parse_experiment_result(response)
        summary_evals = result["runs"][0].summary_evaluations
        assert summary_evals["overall_score"] == {
            "value": 0.88,
            "higher_is_better": False,
            "type": "score",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }
        assert summary_evals["overall_pass"] == {
            "value": True,
            "type": "boolean",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }
        assert summary_evals["quality"] == {
            "value": "high",
            "type": "categorical",
            "reasoning": None,
            "assessment": None,
            "status": None,
            "error": None,
        }

    def test_parse_experiment_result_preserves_status_and_error(self):
        """_parse_experiment_result surfaces status and error from eval metric events."""
        response = {
            "data": {
                "id": "exp-1",
                "type": "experiment_events",
                "attributes": {
                    "spans": [
                        {
                            "span_id": "s1",
                            "trace_id": "t1",
                            "name": "task",
                            "start_ns": 0,
                            "duration": 1,
                            "meta": {
                                "input": {},
                                "output": "out",
                                "expected_output": None,
                                "metadata": {},
                                "error": {},
                            },
                            "tags": [],
                            "eval_metrics": [
                                {
                                    "label": "correctness",
                                    "metric_type": "score",
                                    "score_value": None,
                                    "status": "error",
                                    "error": {"type": "RuntimeError", "message": "evaluator crashed"},
                                }
                            ],
                        }
                    ],
                    "summary_metrics": [],
                },
            }
        }

        result = _parse_experiment_result(response)
        ev = result["runs"][0].rows[0]["evaluations"]["correctness"]
        assert ev["status"] == "error"
        assert ev["error"] == {"type": "RuntimeError", "message": "evaluator crashed"}


MOCK_PULL_RESPONSE = {
    "data": {
        "id": "mock-experiment-id",
        "type": "experiment_events",
        "attributes": {
            "spans": [
                {
                    "duration": 500_000_000,
                    "eval_metrics": [
                        {
                            "label": "correctness",
                            "metric_type": "score",
                            "score_value": 0.9,
                            "timestamp_ms": MOCK_TIMESTAMP_NS // 1_000_000,
                            "assessment": "pass",
                            "reasoning": "Correct",
                        }
                    ],
                    "meta": {
                        "input": {"question": "What is the capital of France?"},
                        "output": {"answer": "Paris"},
                        "expected_output": {"answer": "Paris"},
                        "metadata": {"experiment_name": "test-exp"},
                        "error": {},
                    },
                    "name": "my_task",
                    "span_id": "abc123",
                    "start_ns": MOCK_TIMESTAMP_NS,
                    "status": "ok",
                    "tags": [
                        "dataset_record_id:rec-uuid-1",
                        "experiment_id:mock-experiment-id",
                        "dataset_id:mock-dataset-id",
                        "project_id:mock-project-id",
                    ],
                    "trace_id": "def456",
                }
            ],
            "summary_metrics": [],
        },
    }
}


def _make_pulled_experiment(
    llmobs,
    name="test_experiment",
    exp_id="mock-original-exp-id",
    project_id="mock-project-id",
    dataset_id="mock-dataset-id",
    dataset_name="mock-dataset-name",
    project_name="my-project",
    evaluators=None,
    summary_evaluators=None,
):
    """Build a SyncExperiment as returned by LLMObs.pull_experiment() without backend calls."""
    inner = Experiment(
        name=name,
        project_name=project_name,
        evaluators=evaluators or [],
        summary_evaluators=summary_evaluators,
        _llmobs_instance=llmobs._instance,
    )
    inner._id = exp_id
    inner._project_id = project_id
    inner._dataset_id = dataset_id
    inner._tags["dataset_name"] = dataset_name
    return SyncExperiment(name=name, _experiment=inner, _result=None)


def _mock_experiment_meta(
    name="test-exp",
    project_name="mock-project-name",
    project_id="mock-project-id",
    dataset_id="mock-dataset-id",
):
    """Return a MagicMock mimicking the Experiment object returned by DNEClient.experiment_get."""
    m = mock.MagicMock()
    m.name = name
    m._project_name = project_name
    m._project_id = project_id
    m._dataset = mock.MagicMock()
    m._dataset._id = dataset_id
    return m


class TestPullExperiment:
    def test_pull_experiment_by_id(self, llmobs):
        """pull_experiment() calls experiment_get and experiment_events_get, returns populated SyncExperiment."""
        with (
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_get", return_value=_mock_experiment_meta()
            ) as mock_meta,
            mock.patch.object(
                llmobs._instance._dne_client, "experiment_events_get", return_value=MOCK_PULL_RESPONSE
            ) as mock_events,
        ):
            exp = llmobs.pull_experiment("mock-experiment-id")

        mock_meta.assert_called_once_with("mock-experiment-id")
        mock_events.assert_called_once_with(experiment_id="mock-experiment-id")
        assert isinstance(exp, SyncExperiment)
        assert exp.result is not None
        assert exp._id == "mock-experiment-id"
        assert exp.name == "test-exp"
        rows = exp.result["runs"][0].rows
        assert len(rows) == 1
        assert rows[0]["span_id"] == "abc123"
        assert rows[0]["trace_id"] == "def456"
        assert rows[0]["input"] == {"question": "What is the capital of France?"}
        assert rows[0]["output"] == {"answer": "Paris"}

    def test_pull_experiment_sets_metadata_from_response(self, llmobs):
        """pull_experiment() populates _id, _project_id, and _dataset_id from experiment_get."""
        with (
            mock.patch.object(llmobs._instance._dne_client, "experiment_get", return_value=_mock_experiment_meta()),
            mock.patch.object(llmobs._instance._dne_client, "experiment_events_get", return_value=MOCK_PULL_RESPONSE),
        ):
            exp = llmobs.pull_experiment("mock-experiment-id")

        assert exp._id == "mock-experiment-id"
        assert exp._dataset_id == "mock-dataset-id"
        assert exp._project_id == "mock-project-id"

    def test_pull_experiment_parses_eval_metrics(self, llmobs):
        """pull_experiment() correctly parses evaluations onto result rows."""
        with (
            mock.patch.object(llmobs._instance._dne_client, "experiment_get", return_value=_mock_experiment_meta()),
            mock.patch.object(llmobs._instance._dne_client, "experiment_events_get", return_value=MOCK_PULL_RESPONSE),
        ):
            exp = llmobs.pull_experiment("mock-experiment-id")

        evals = exp.result["runs"][0].rows[0]["evaluations"]
        assert "correctness" in evals
        assert evals["correctness"]["value"] == 0.9
        assert evals["correctness"]["type"] == "score"
        assert evals["correctness"]["assessment"] == "pass"

    def test_pull_experiment_populates_duration_and_span_name(self, llmobs):
        """pull_experiment() correctly populates duration and span_name on each result row."""
        with (
            mock.patch.object(llmobs._instance._dne_client, "experiment_get", return_value=_mock_experiment_meta()),
            mock.patch.object(llmobs._instance._dne_client, "experiment_events_get", return_value=MOCK_PULL_RESPONSE),
        ):
            exp = llmobs.pull_experiment("mock-experiment-id")

        row = exp.result["runs"][0].rows[0]
        assert row["duration"] == 500_000_000
        assert row["span_name"] == "my_task"

    def test_pull_experiment_requires_id(self, llmobs):
        """pull_experiment('') raises ValueError."""
        with pytest.raises(ValueError, match="experiment_id is required"):
            llmobs.pull_experiment("")

    def test_run_without_task_raises(self, llmobs):
        """Calling run() on a pulled experiment (no task/dataset) must raise ValueError."""
        exp = _make_pulled_experiment(llmobs, evaluators=[dummy_evaluator])
        with pytest.raises(ValueError, match="task and dataset are required to run an experiment from scratch"):
            exp.run()


@pytest.mark.parametrize(
    "gitmetadata_tags,fallback_url,fallback_sha,expected",
    [
        # gitmetadata wins outright; fallback would not be consulted
        (
            ("https://github.com/from-env", "envsha", ""),
            "ignored",
            "ignored",
            ("https://github.com/from-env", "envsha"),
        ),
        # gitmetadata empty, fallback supplies both
        (("", "", ""), "https://github.com/from-shell", "shellsha", ("https://github.com/from-shell", "shellsha")),
        # gitmetadata partial, fallback fills the missing field
        (
            ("https://github.com/from-env", "", ""),
            "https://github.com/from-shell",
            "shellsha",
            ("https://github.com/from-env", "shellsha"),
        ),
    ],
    ids=["gitmetadata-wins", "fallback-only", "partial-merge"],
)
def test_resolve_llmobs_git_metadata(gitmetadata_tags, fallback_url, fallback_sha, expected):
    from ddtrace.llmobs._utils import resolve_llmobs_git_metadata

    with (
        mock.patch("ddtrace.llmobs._utils.gitmetadata.get_git_tags", return_value=gitmetadata_tags),
        mock.patch("ddtrace.llmobs._utils._git.extract_commit_sha", return_value=fallback_sha),
        mock.patch("ddtrace.llmobs._utils._git.extract_repository_url", return_value=fallback_url),
    ):
        assert resolve_llmobs_git_metadata() == expected


def test_resolve_llmobs_git_metadata_returns_empty_when_fallback_fails():
    from ddtrace.llmobs._utils import resolve_llmobs_git_metadata

    with (
        mock.patch("ddtrace.llmobs._utils.gitmetadata.get_git_tags", return_value=("", "", "")),
        mock.patch("ddtrace.llmobs._utils._git.extract_commit_sha", side_effect=ValueError("not a git repo")),
        mock.patch("ddtrace.llmobs._utils._git.extract_repository_url", side_effect=ValueError("not a git repo")),
    ):
        assert resolve_llmobs_git_metadata() == ("", "")


def test_resolve_llmobs_git_metadata_strips_url_credentials():
    from ddtrace.llmobs._utils import resolve_llmobs_git_metadata

    with (
        mock.patch("ddtrace.llmobs._utils.gitmetadata.get_git_tags", return_value=("", "", "")),
        mock.patch("ddtrace.llmobs._utils._git.extract_commit_sha", return_value="abc"),
        mock.patch(
            "ddtrace.llmobs._utils._git.extract_repository_url",
            return_value="https://x-token:secret@github.com/example/repo.git",
        ),
    ):
        url, _ = resolve_llmobs_git_metadata()
    assert "secret" not in url


def test_resolve_llmobs_git_metadata_honors_disable_flag():
    """Setting DD_TRACE_GIT_METADATA_ENABLED=false must suppress both the env-var read and the git-CLI fallback."""
    from ddtrace.llmobs._utils import resolve_llmobs_git_metadata

    with (
        mock.patch("ddtrace.llmobs._utils.gitmetadata.config.enabled", False),
        mock.patch("ddtrace.llmobs._utils.gitmetadata.get_git_tags") as gm_mock,
        mock.patch("ddtrace.llmobs._utils._git.extract_commit_sha") as sha_mock,
        mock.patch("ddtrace.llmobs._utils._git.extract_repository_url") as url_mock,
    ):
        assert resolve_llmobs_git_metadata() == ("", "")
    gm_mock.assert_not_called()
    sha_mock.assert_not_called()
    url_mock.assert_not_called()


def test_experiment_tags_pick_up_resolver_output():
    dataset = _make_dataset_with_records([{"input_data": {"prompt": "hi"}}])
    with mock.patch(
        "ddtrace.llmobs._experiment.resolve_llmobs_git_metadata",
        return_value=("https://github.com/example/repo", "abc123"),
    ):
        exp = Experiment(
            name="test",
            task=dummy_task,
            dataset=dataset,
            evaluators=[dummy_evaluator],
            project_name="test-project",
        )
    assert exp._tags["git.commit.sha"] == "abc123"
    assert exp._tags["git.repository_url"] == "https://github.com/example/repo"


def test_experiment_user_supplied_git_tags_take_precedence():
    dataset = _make_dataset_with_records([{"input_data": {"prompt": "hi"}}])
    with mock.patch(
        "ddtrace.llmobs._experiment.resolve_llmobs_git_metadata",
        return_value=("https://github.com/example/repo", "abc123"),
    ):
        exp = Experiment(
            name="test",
            task=dummy_task,
            dataset=dataset,
            evaluators=[dummy_evaluator],
            project_name="test-project",
            tags={"git.commit.sha": "user-override"},
        )
    assert exp._tags["git.commit.sha"] == "user-override"
    assert exp._tags["git.repository_url"] == "https://github.com/example/repo"


def _fake_response(body, status=200):
    """Return a mock mimicking ddtrace.internal.utils.http.Response."""
    resp = mock.MagicMock()
    resp.status = status
    resp.get_json.return_value = body
    return resp


def _experiment_list_page(experiment_ids, after=None, **attr_overrides):
    """Build a JSON:API list-experiments response page as returned by the v2 experiments endpoint."""
    data = []
    for exp_id in experiment_ids:
        attributes = {
            "name": f"{exp_id}-run",
            "experiment": "nightly-eval",
            "project_id": "mock-project-id",
            "dataset_id": "mock-dataset-id",
            "dataset_version": 3,
            "dataset_name": "mock-dataset-name",
            "description": "a description",
            "config": {"model": "gpt-4"},
            "run_count": 1,
            "metadata": {"tags": ["git.commit.sha:abc123", "experiment_name:nightly-eval"]},
            "parent_experiment_id": "mock-parent-id",
            # Mirrors the shape returned by the live v2 experiments endpoint.
            "aggregate_data": {
                "evaluations": {"custom": None, "summary": None},
                "total_spans": 4,
                "total_errors": 0,
                "total_tokens": 654,
                "total_duration_ns": 500000000,
                "total_input_tokens": 621,
                "total_output_tokens": 33,
                "estimated_total_cost": 44250,
            },
            "status": "completed",
            "error": None,
            "created_at": "2026-07-01T00:00:00Z",
            "updated_at": "2026-07-01T00:05:00Z",
        }
        attributes.update(attr_overrides)
        data.append({"id": exp_id, "type": "experiments", "attributes": attributes})
    return {"data": data, "meta": {"after": after or ""}}


class TestExperimentList:
    def test_experiment_list_maps_response_fields(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(client, "request", return_value=_fake_response(_experiment_list_page(["exp-1"]))):
            summaries = client.experiment_list()

        assert len(summaries) == 1
        summary = summaries[0]
        assert summary["id"] == "exp-1"
        assert summary["name"] == "exp-1-run"
        assert summary["experiment"] == "nightly-eval"
        assert summary["project_id"] == "mock-project-id"
        assert summary["dataset_id"] == "mock-dataset-id"
        assert summary["dataset_version"] == 3
        assert summary["description"] == "a description"
        assert summary["config"] == {"model": "gpt-4"}
        assert summary["run_count"] == 1
        assert summary["tags"] == ["git.commit.sha:abc123", "experiment_name:nightly-eval"]
        assert summary["parent_experiment_id"] == "mock-parent-id"
        assert summary["aggregate_data"]["total_tokens"] == 654
        assert summary["aggregate_data"]["estimated_total_cost"] == 44250
        assert summary["aggregate_data"]["evaluations"] == {"custom": None, "summary": None}
        assert summary["status"] == "completed"
        assert summary["error"] is None
        assert summary["created_at"] == "2026-07-01T00:00:00Z"
        assert summary["updated_at"] == "2026-07-01T00:05:00Z"
        # dataset_name is only populated when include[dataset_names]=true is requested, which this
        # client does not do, so it is deliberately not surfaced. dataset_name is available as a tag.
        assert "dataset_name" not in summary

    def test_experiment_list_serializes_filters(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(
            client, "request", return_value=_fake_response(_experiment_list_page([]))
        ) as mock_request:
            client.experiment_list(
                experiment_name="nightly-eval",
                metadata_filter={"tags": ["git.commit.sha:abc123"]},
                parent_experiment_ids=["parent-1", "parent-2"],
                project_id="proj-1",
                dataset_id="ds-1",
                is_deleted=True,
                page_limit=250,
            )

        method, path = mock_request.call_args[0]
        assert method == "GET"
        assert path.startswith("/api/v2/llm-obs/v1/experiments?")
        query = urllib.parse.parse_qs(path.split("?", 1)[1])
        assert query["page[limit]"] == ["250"]
        assert query["filter[experiment]"] == ["nightly-eval"]
        assert query["filter[metadata]"] == ['{"tags":["git.commit.sha:abc123"]}']
        assert query["filter[parent_experiment_id]"] == ["parent-1", "parent-2"]
        assert query["filter[project_id]"] == ["proj-1"]
        assert query["filter[dataset_id]"] == ["ds-1"]
        assert query["filter[is_deleted]"] == ["true"]
        assert "page[cursor]" not in query

    def test_experiment_list_omits_unset_filters(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(
            client, "request", return_value=_fake_response(_experiment_list_page([]))
        ) as mock_request:
            client.experiment_list()

        query = urllib.parse.parse_qs(mock_request.call_args[0][1].split("?", 1)[1])
        assert query == {"page[limit]": ["100"]}

    @pytest.mark.parametrize("page_limit,expected", [(0, "1"), (-5, "1"), (10_000, "5000"), (1, "1")])
    def test_experiment_list_clamps_page_limit(self, llmobs, page_limit, expected):
        client = llmobs._instance._dne_client
        with mock.patch.object(
            client, "request", return_value=_fake_response(_experiment_list_page([]))
        ) as mock_request:
            client.experiment_list(page_limit=page_limit)

        query = urllib.parse.parse_qs(mock_request.call_args[0][1].split("?", 1)[1])
        assert query["page[limit]"] == [expected]

    def test_experiment_list_follows_meta_after_cursor(self, llmobs):
        """The v2 experiments endpoint returns the next-page cursor at meta.after (not meta.page.after)."""
        client = llmobs._instance._dne_client
        pages = [
            _fake_response(_experiment_list_page(["exp-1", "exp-2"], after="cursor-1")),
            _fake_response(_experiment_list_page(["exp-3"], after="cursor-2")),
            _fake_response(_experiment_list_page(["exp-4"])),
        ]
        with mock.patch.object(client, "request", side_effect=pages) as mock_request:
            summaries = client.experiment_list(page_limit=2)

        assert [s["id"] for s in summaries] == ["exp-1", "exp-2", "exp-3", "exp-4"]
        assert mock_request.call_count == 3
        cursors = [
            urllib.parse.parse_qs(call[0][1].split("?", 1)[1]).get("page[cursor]")
            for call in mock_request.call_args_list
        ]
        assert cursors == [None, ["cursor-1"], ["cursor-2"]]

    def test_experiment_list_stops_at_max_results(self, llmobs):
        """max_results must stop pagination, not just truncate after walking every page."""
        client = llmobs._instance._dne_client
        pages = [
            _fake_response(_experiment_list_page(["exp-1", "exp-2", "exp-3"], after="cursor-1")),
            _fake_response(_experiment_list_page(["exp-4", "exp-5", "exp-6"], after="cursor-2")),
        ]
        with mock.patch.object(client, "request", side_effect=pages) as mock_request:
            summaries = client.experiment_list(page_limit=3, max_results=4)

        assert [s["id"] for s in summaries] == ["exp-1", "exp-2", "exp-3", "exp-4"]
        assert mock_request.call_count == 2

    def test_experiment_list_max_results_within_first_page(self, llmobs):
        client = llmobs._instance._dne_client
        page = _fake_response(_experiment_list_page(["exp-1", "exp-2", "exp-3"], after="cursor-1"))
        with mock.patch.object(client, "request", return_value=page) as mock_request:
            summaries = client.experiment_list(max_results=2)

        assert [s["id"] for s in summaries] == ["exp-1", "exp-2"]
        assert mock_request.call_count == 1

    @pytest.mark.parametrize("max_results", [0, -1])
    def test_experiment_list_rejects_non_positive_max_results(self, llmobs, max_results):
        """max_results=0 must not quietly return one row, and must not issue a request."""
        client = llmobs._instance._dne_client
        with mock.patch.object(client, "request") as mock_request:
            with pytest.raises(ValueError, match="max_results must be at least 1"):
                client.experiment_list(max_results=max_results)

        mock_request.assert_not_called()

    def test_experiment_list_without_max_results_walks_all_pages(self, llmobs):
        client = llmobs._instance._dne_client
        pages = [
            _fake_response(_experiment_list_page(["exp-1"], after="cursor-1")),
            _fake_response(_experiment_list_page(["exp-2"], after="cursor-2")),
            _fake_response(_experiment_list_page(["exp-3"])),
        ]
        with mock.patch.object(client, "request", side_effect=pages) as mock_request:
            summaries = client.experiment_list()

        assert len(summaries) == 3
        assert mock_request.call_count == 3

    def test_experiment_list_stops_on_empty_page(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(
            client, "request", return_value=_fake_response({"data": [], "meta": {}})
        ) as mock_request:
            assert client.experiment_list() == []
        assert mock_request.call_count == 1

    def test_experiment_list_handles_missing_body(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(client, "request", return_value=_fake_response(None)):
            assert client.experiment_list() == []

    def test_experiment_list_raises_on_error_status(self, llmobs):
        client = llmobs._instance._dne_client
        with mock.patch.object(client, "request", return_value=_fake_response({"errors": ["nope"]}, status=403)):
            with pytest.raises(ValueError, match="Failed to list experiments: 403"):
                client.experiment_list()


class TestListExperiments:
    def test_list_experiments_resolves_project_and_forwards_args(self, llmobs):
        client = llmobs._instance._dne_client
        with (
            mock.patch.object(
                client, "project_create_or_get", return_value={"name": "my-project", "_id": "resolved-project-id"}
            ) as mock_project,
            mock.patch.object(client, "experiment_list", return_value=[]) as mock_list,
        ):
            llmobs.list_experiments(
                experiment_name="nightly-eval",
                metadata_filter={"tags": ["git.commit.sha:abc123"]},
                parent_experiment_ids=["parent-1"],
                project_name="my-project",
                page_limit=500,
            )

        mock_project.assert_called_once_with("my-project")
        mock_list.assert_called_once_with(
            experiment_name="nightly-eval",
            metadata_filter={"tags": ["git.commit.sha:abc123"]},
            parent_experiment_ids=["parent-1"],
            project_id="resolved-project-id",
            page_limit=500,
            max_results=None,
        )

    def test_list_experiments_forwards_max_results(self, llmobs):
        client = llmobs._instance._dne_client
        with (
            mock.patch.object(client, "project_create_or_get", return_value={"name": "p", "_id": "p-id"}),
            mock.patch.object(client, "experiment_list", return_value=[]) as mock_list,
        ):
            llmobs.list_experiments(max_results=20)

        assert mock_list.call_args[1]["max_results"] == 20

    def test_list_experiments_defaults_to_cached_project(self, llmobs):
        """The default project is requested as None so the client can serve it from its cache."""
        client = llmobs._instance._dne_client
        with (
            mock.patch.object(
                client, "project_create_or_get", return_value={"name": "default", "_id": "default-project-id"}
            ) as mock_project,
            mock.patch.object(client, "experiment_list", return_value=[]) as mock_list,
        ):
            llmobs.list_experiments()

        mock_project.assert_called_once_with(None)
        assert mock_list.call_args[1]["project_id"] == "default-project-id"

    def test_list_experiments_raises_on_project_resolution_failure(self, llmobs):
        """Listing must not silently widen to every project in the org when project lookup fails."""
        client = llmobs._instance._dne_client
        with (
            mock.patch.object(client, "project_create_or_get", side_effect=ValueError("boom")),
            mock.patch.object(client, "experiment_list") as mock_list,
        ):
            with pytest.raises(ValueError, match="Failed to resolve project"):
                llmobs.list_experiments()

        mock_list.assert_not_called()

    def test_list_experiments_raises_on_empty_project_id(self, llmobs):
        client = llmobs._instance._dne_client
        with (
            mock.patch.object(client, "project_create_or_get", return_value={"name": "default", "_id": ""}),
            mock.patch.object(client, "experiment_list") as mock_list,
        ):
            with pytest.raises(ValueError, match="Got no project ID"):
                llmobs.list_experiments()

        mock_list.assert_not_called()

    def test_list_experiments_returns_summaries(self, llmobs):
        client = llmobs._instance._dne_client
        summaries = [{"id": "exp-1", "status": "completed", "aggregate_data": {"correctness": {"avg": 0.9}}}]
        with (
            mock.patch.object(client, "project_create_or_get", return_value={"name": "p", "_id": "p-id"}),
            mock.patch.object(client, "experiment_list", return_value=summaries),
        ):
            assert llmobs.list_experiments() == summaries

    def test_list_experiments_requires_llmobs_enabled(self, monkeypatch, llmobs):
        # Restore the flag before the llmobs fixture calls disable() during teardown.
        with monkeypatch.context() as patch:
            patch.setattr(llmobs, "enabled", False)
            with pytest.raises(ValueError, match="LLMObs is not enabled"):
                llmobs.list_experiments()


class _EvalPostClient:
    """Stub HTTP client that uses the real experiment_eval_post and answers each request via ``status_for``."""

    experiment_eval_post = LLMObsExperimentsClient.experiment_eval_post

    def __init__(self, status_for):
        self.status_for = status_for
        self.posts: list[tuple[list[int], Optional[int]]] = []

    def request(self, method, path, *, body):
        rows = [m["row"] for m in body["data"]["attributes"]["metrics"]]
        status = self.status_for(rows)
        if status is None:
            self.posts.append((rows, None))
            raise ConnectionError("mock connection error")
        self.posts.append((rows, status))
        return SimpleNamespace(status=status, get_json=lambda: {"error": "mock rejection"})


class _EvalPostExperiment:
    """Stub experiment that runs the real _run_tasks_with_evaluators over rows 1..n, one metric per row."""

    _run_tasks_with_evaluators = Experiment._run_tasks_with_evaluators
    _post_eval_metrics = Experiment._post_eval_metrics
    _post_eval_metrics_split = Experiment._post_eval_metrics_split
    _id = "local-test"
    _tags: dict = {}

    def __init__(self, client, rows=(1, 2, 3)):
        self._rows = list(rows)
        self._llmobs_instance = SimpleNamespace(enabled=True, _dne_client=client, flush=lambda: None)

    def _get_subset_dataset(self, sample_size):
        return self._rows

    async def _process_record(self, indexed_row, *args, **kwargs):
        return indexed_row[1]

    async def _evaluate_record(self, row, *args, **kwargs):
        return {"row": row}

    def _generate_metrics_for_record(self, task_result, evaluation):
        return [evaluation]

    def _check_task_result_error(self, *args):
        pass


def _run_eval_post_experiment(status_for, jobs=1, rows=(1, 2, 3)):
    client = _EvalPostClient(status_for)
    with mock.patch("ddtrace.llmobs._experiment.logger") as mock_logger:
        _, evaluations = asyncio.run(
            _EvalPostExperiment(client, rows)._run_tasks_with_evaluators(jobs=jobs, run=None, raise_errors=True)
        )
    assert len(evaluations) == len(rows)
    warnings = [call.args[0] % call.args[1:] for call in mock_logger.warning.call_args_list]
    return client.posts, warnings


def _dropped(count, reason):
    return f"Dropped {count} experiment evaluation metric(s) for experiment local-test: {reason}"


def test_eval_post_all_accepted_posts_each_batch_once():
    posts, warnings = _run_eval_post_experiment(lambda rows: 202)
    assert posts == [([1], 202), ([2], 202), ([3], 202)]
    assert warnings == []


def test_eval_post_413_does_not_block_later_rows():
    posts, warnings = _run_eval_post_experiment(lambda rows: 413 if 1 in rows else 202)
    assert posts == [([1], 413), ([2], 202), ([3], 202)]
    assert warnings == [_dropped(1, "intake returned status 413")]


def test_eval_post_413_batch_is_split_and_only_bad_metric_dropped():
    posts, warnings = _run_eval_post_experiment(lambda rows: 413 if 3 in rows else 202, jobs=4, rows=(1, 2, 3, 4))
    assert posts == [
        ([1, 2, 3, 4], 413),
        ([1, 2], 202),
        ([3, 4], 413),
        ([3], 413),
        ([4], 202),
    ]
    assert warnings == [_dropped(1, "intake returned status 413")]


def test_eval_post_other_4xx_drops_batch_without_splitting():
    posts, warnings = _run_eval_post_experiment(lambda rows: 400 if 1 in rows else 202, jobs=2, rows=(1, 2, 3, 4))
    assert posts == [([1, 2], 400), ([3, 4], 202)]
    assert warnings == [_dropped(2, "intake returned status 400")]


@pytest.mark.parametrize("status", [503, 429, None], ids=["5xx", "429", "connection-error"])
def test_eval_post_transient_failure_does_not_drop_later_rows(status):
    attempts = {"row_1": 0}

    def status_for(rows):
        if 1 in rows:
            attempts["row_1"] += 1
            if attempts["row_1"] == 1:
                return status
        return 202

    posts, warnings = _run_eval_post_experiment(status_for)
    # Row 1 is resent once, with the final flush, after rows 2 and 3 went through.
    assert posts == [([1], status), ([2], 202), ([3], 202), ([1], 202)]
    assert warnings == []


def test_eval_post_persistent_transient_failure_is_retried_once_then_dropped():
    posts, warnings = _run_eval_post_experiment(lambda rows: 503 if 1 in rows else 202)
    assert posts == [([1], 503), ([2], 202), ([3], 202), ([1], 503)]
    assert warnings == [_dropped(1, "intake returned status 503")]
