import asyncio
import json
import os
import shutil
import signal
from unittest.mock import AsyncMock
from unittest.mock import Mock

import pytest

from ddtrace.llmobs import LLMObs
from ddtrace.llmobs.throng import create_throng_task


def _process(output, status=0):
    return Mock(returncode=status, communicate=AsyncMock(return_value=(output, None)), wait=AsyncMock())


pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")


@pytest.mark.parametrize("install", [False, True])
def test_throng_plan_target(tmp_path, monkeypatch, install):
    final = {
        "type": "result",
        "exit_code": 0,
        "outcome": {"text": "Inspect parser", "stopped": None},
        "cost": {"total": {"input_tokens": 2, "output_tokens": 6, "calls": 1, "other": 3}},
    }
    result = _process(b'{"type":"session.turn","text":"private"}\n' + json.dumps(final).encode())
    binary = str(tmp_path / "throng")
    mise = str(tmp_path / "mise")
    spawn = AsyncMock(side_effect=[_process(b""), _process(binary.encode()), result] if install else [result])
    annotate = Mock()
    monkeypatch.setattr(LLMObs, "annotate", annotate)
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = create_throng_task(str(tmp_path), install=install)
    spawn.assert_not_called()
    prompt = "--edit\n$(echo unsafe)"
    assert asyncio.run(task(prompt, {"instructions": "Review only"})) == "Inspect parser"
    if install:
        assert spawn.await_args_list[0].args == (mise, "--no-config", "install", "aqua:Mattbusel/throng@0.5.20")
        assert spawn.await_args_list[1].args == (
            mise,
            "--no-config",
            "which",
            "--tool",
            "aqua:Mattbusel/throng@0.5.20",
            "throng",
        )
    assert spawn.await_args is not None
    assert spawn.await_args.kwargs["start_new_session"] is True
    assert spawn.await_args.args == (binary, "--repo", ".", "--mode", "plan", "--json", "-p", "-")
    result.communicate.assert_awaited_once_with(("Review only\n\n" + prompt).encode())
    annotate.assert_called_once_with(metrics={"throng_input_tokens": 2, "throng_output_tokens": 6, "throng_calls": 1})


@pytest.mark.parametrize(
    "output", [b"", b"private", b'{"type":"result","exit_code":0,"outcome":{"text":"private","stopped":"budget"}}']
)
def test_throng_plan_target_rejects_incomplete_results(tmp_path, monkeypatch, output):
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=_process(output)))
    with pytest.raises(RuntimeError, match="complete plan") as exc:
        asyncio.run(create_throng_task(str(tmp_path))("Review", None))
    assert "private" not in str(exc.value)


def test_throng_plan_target_validates_before_install(tmp_path, monkeypatch):
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    task = create_throng_task(str(tmp_path), install=True)
    with pytest.raises(ValueError, match="input_data"):
        asyncio.run(task("", None))
    with pytest.raises(ValueError, match="instructions"):
        asyncio.run(task("Review", {"instructions": 2}))
    (tmp_path / ".mcp.json").write_text("{}")
    with pytest.raises(ValueError, match="MCP"):
        asyncio.run(task("Review", None))
    spawn.assert_not_called()


@pytest.mark.parametrize("install", [False, True])
@pytest.mark.parametrize("question,instructions", [("\ud800", ""), ("Review", "\udfff")])
def test_throng_plan_target_encodes_before_spawn(tmp_path, monkeypatch, install, question, instructions):
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))
    task = create_throng_task(str(tmp_path), install=install)
    with pytest.raises(RuntimeError, match="Throng failed"):
        asyncio.run(task(question, {"instructions": instructions}))
    spawn.assert_not_called()


def test_throng_plan_target_cancellation(tmp_path, monkeypatch):
    proc = _process(b"", None)
    kill_group = Mock()
    monkeypatch.setattr(os, "killpg", kill_group)
    proc.pid = 123
    proc.communicate.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / name))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(create_throng_task(str(tmp_path))("Review", None))
    kill_group.assert_called_once_with(123, signal.SIGKILL)
    proc.wait.assert_awaited_once()
