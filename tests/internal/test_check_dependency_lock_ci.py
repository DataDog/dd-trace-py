from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_dependency_lock_ci as dependency_ci


REDIS = "dd-gitlab/contrib/redis"


def test_dependency_gate_requires_every_shard():
    statuses = {f"{REDIS} 1/3": "SUCCESS", f"{REDIS} 3/3": "SUCCESS", "dd-gitlab/unrelated": "FAILURE"}
    assert dependency_ci.check_jobs({REDIS: None}, statuses) == ([], [REDIS])

    statuses[f"{REDIS} 2/3"] = "FAILURE"
    assert dependency_ci.check_jobs({REDIS: None}, statuses) == ([f"{REDIS} 2/3"], [REDIS])

    statuses[f"{REDIS} 2/3"] = "SUCCESS"
    assert dependency_ci.check_jobs({REDIS: None}, statuses) == ([], [])


def test_dependency_gate_requires_the_complete_matrix():
    job = "dd-gitlab/contrib/redis::ddtest-run-3.13"
    statuses = {f"{job}: [env1, 0]": "SUCCESS", f"{job}-other: [env2, 0]": "SUCCESS"}
    assert dependency_ci.check_jobs({job: 2}, statuses) == ([], [job])

    statuses[f"{job}: [env1, 1]"] = "SUCCESS"
    assert dependency_ci.check_jobs({job: 2}, statuses) == ([], [])


def test_affected_jobs_use_lock_ownership(monkeypatch):
    lock = Path("tests/requirements_locks/redis-3.13.txt")
    other_lock = Path("tests/requirements_locks/other-3.13.txt")
    monkeypatch.setattr(dependency_ci, "get_suites", lambda: {"contrib::redis": {}, "contrib::other": {}})
    monkeypatch.setattr(
        dependency_ci,
        "get_test_environments",
        lambda **_: {
            "contrib::redis": (SimpleNamespace(lockfile=lock),),
            "contrib::other": (SimpleNamespace(lockfile=other_lock),),
        },
    )
    assert dependency_ci.affected_jobs({lock}) == {REDIS: None}
    with pytest.raises(ValueError, match="No test environments own"):
        dependency_ci.affected_jobs({Path("tests/requirements_locks/unknown.txt")})
