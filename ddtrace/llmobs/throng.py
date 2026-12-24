"""Throng planning tasks for LLM Observability experiments."""

import asyncio
from collections.abc import Callable
from collections.abc import Coroutine
from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import signal
from typing import Any
from typing import Optional

from ddtrace.llmobs import LLMObs


_RELEASE = "aqua:Mattbusel/throng@0.5.20"


async def _run(binary: str, *args: str, root: Path, timeout: float, prompt: Optional[bytes] = None) -> bytes:
    process = await asyncio.create_subprocess_exec(
        binary,
        *args,
        cwd=root,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE if prompt is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(prompt), timeout)
    except (asyncio.CancelledError, asyncio.TimeoutError, OSError):
        # A tool can still hold stdout after the CLI exits. Terminate the
        # dedicated group even if the direct child already has a return code.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        raise
    if process.returncode:
        raise RuntimeError("Throng task failed. Check the CLI installation and provider configuration.")
    return stdout


def create_throng_task(
    repository: str, *, install: bool = False, timeout: float = 300
) -> Callable[[object, Optional[Mapping[str, object]]], Coroutine[Any, Any, str]]:
    """Create a task to compare planning instructions across repository questions.

    Pass this function as the task to ``LLMObs.async_experiment``. Each record's ``input_data`` must
    be a nonempty string. An optional ``instructions`` string in the experiment config
    precedes each question. Evaluators receive the final plan. Throng token and call
    counts become metrics on the current task span.

    :param repository: Trusted POSIX checkout in an isolated environment. Plan mode can use tools,
        retain sessions and send repository context to the configured model provider.
    :param install: Allow mise to install the pinned GitHub release when a task runs.
        Defaults to using an existing Throng executable on PATH.
    :param timeout: Maximum seconds per subprocess.
    """
    if os.name != "posix":
        raise NotImplementedError("Throng tasks require POSIX process groups")
    root = Path(repository).resolve(strict=True)
    if not root.is_dir() or timeout <= 0:
        raise ValueError("Expected a repository directory and positive timeout")

    async def throng_plan(input_data: object, config: Optional[Mapping[str, object]]) -> str:
        if not isinstance(input_data, str) or not input_data.strip():
            raise ValueError("Expected a non-empty question in input_data")
        instructions = (config or {}).get("instructions", "")
        if not isinstance(instructions, str):
            raise ValueError("Expected a string in config['instructions']")
        prompt = f"{instructions}\n\n{input_data}" if instructions else input_data
        if any((root / p).exists() for p in (".mcp.json", ".throng/config.toml", ".throng/mcp.json")):
            raise ValueError("Use a checkout without repository Throng or MCP configuration")
        binary = shutil.which("mise" if install else "throng")
        if not binary or not Path(binary).is_absolute():
            raise RuntimeError("Install the requested CLI on a trusted absolute PATH")
        try:
            encoded_prompt = prompt.encode()
            if install:
                await _run(binary, "--no-config", "install", _RELEASE, root=root, timeout=timeout)
                path = await _run(
                    binary, "--no-config", "which", "--tool", _RELEASE, "throng", root=root, timeout=timeout
                )
                binary = path.decode().strip()
                if not Path(binary).is_absolute():
                    raise RuntimeError("Could not resolve the installed Throng executable")
            raw = await _run(
                binary,
                "--repo",
                ".",
                "--mode",
                "plan",
                "--json",
                "-p",
                "-",
                prompt=encoded_prompt,
                root=root,
                timeout=timeout,
            )
        except (OSError, asyncio.TimeoutError, UnicodeError):
            raise RuntimeError("Throng failed. Check the CLI installation and timeout.") from None

        # Intermediate events can include tool output. Only score complete plans.
        try:
            final = json.loads(raw.rstrip().splitlines()[-1])
            outcome = final["outcome"]
            text = outcome["text"]
            if (
                final["type"] != "result"
                or final["exit_code"] != 0
                or outcome.get("stopped")
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise ValueError
        except (IndexError, KeyError, TypeError, ValueError):
            raise RuntimeError("Throng returned no complete plan") from None

        cost = final.get("cost")
        totals = cost.get("total") if isinstance(cost, dict) else None
        if isinstance(totals, dict):
            metrics = {
                f"throng_{key}": totals[key]
                for key in ("input_tokens", "output_tokens", "calls")
                if isinstance(totals.get(key), int)
            }
            if metrics:
                LLMObs.annotate(metrics=metrics)
        return text

    return throng_plan
