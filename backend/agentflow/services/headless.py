"""Supervisor for headless agent runs.

A headless run starts the harness CLI directly (no tmux, no zellij tab) and reads its
stdout line by line for progress. The supervisor owns three things the terminal path gets
from zellij: stopping the process, delivering an answer to a waiting agent, and reporting
the process's end to the engine (through the same `flowctl exited` endpoint the launcher
script calls).

The engine holds the task lock while it calls into this module, so every callback here is
queued onto the loop and processed by the engine *after* the current call has finished.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import logging

log = logging.getLogger(__name__)


@dataclass
class HeadlessRun:
    """One supervised headless harness process."""

    session_id: int  # AgentSession.id
    proc: asyncio.subprocess.Process
    cwd: Path
    task: str
    role: str
    run_id: int
    engine: Any = field(repr=False, default=None)
    stdin_open: bool = True
    exited: bool = False
    exit_code: int | None = None


class HeadlessSupervisor:
    """Tracks every headless run of this backend process; keyed by AgentSession.id."""

    def __init__(self) -> None:
        self._runs: dict[int, HeadlessRun] = {}
        self._watchers: set[asyncio.Task] = set()

    def __len__(self) -> int:
        return len(self._runs)

    def get(self, session_id: int) -> HeadlessRun | None:
        return self._runs.get(session_id)

    def running(self) -> list[HeadlessRun]:
        return list(self._runs.values())

    async def start(self, *, argv: list[str], env: dict[str, str], cwd: Path, session_id: int,
                    task: str, role: str, run_id: int, engine: Any,
                    on_progress: Callable[[dict[str, Any]], Any] | None = None,
                    on_answer: Callable[[str], str] | None = None,
                    initial_input: str | None = None) -> HeadlessRun:
        """Launch the harness process and start watching its output. `initial_input` (the
        prompt) is fed through stdin and the stream then stays open for later answers
        (`on_answer` shapes each one for the CLI). `on_progress` may be sync or async."""
        process_env = {**os.environ, **env}
        try:
            # The harness runs in its own process group so stop() can signal the whole
            # tree (the CLI itself may spawn helper processes).
            kwargs = {}
            if sys.platform != "win32":
                kwargs["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(cwd), env=process_env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=8 * 1024 * 1024, **kwargs)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Could not start the headless agent process: {exc}") from exc
        run = HeadlessRun(session_id=session_id, proc=proc, cwd=cwd, task=task, role=role, run_id=run_id, engine=engine)
        self._runs[session_id] = run
        if initial_input is not None and on_answer is not None:
            self._enqueue_input(run, on_answer(initial_input))
        watcher = asyncio.get_running_loop().create_task(self._watch(run, on_progress, on_answer))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return run

    # delivery ----------------------------------------------------------------------
    async def send(self, session_id: int, text: str) -> None:
        """Deliver one answer line to a running headless agent's stdin."""
        run = self._runs.get(session_id)
        if run is None:
            raise RuntimeError("The headless agent process is no longer running")
        self._enqueue_input(run, text)

    async def stop(self, session_id: int, *, grace_seconds: float = 5.0) -> None:
        """Ask one headless agent to stop: terminate the process, then kill it if needed."""
        run = self._runs.get(session_id)
        if run is None or run.exited:
            return
        self._terminate(run)
        try:
            await asyncio.wait_for(run.proc.wait(), timeout=grace_seconds)
        except (asyncio.TimeoutError, Exception):
            self._kill(run)

    async def stop_task(self, task: str) -> list[int]:
        """Stop every headless agent of one task; returns the session ids that were running."""
        affected = [run.session_id for run in self._runs.values() if run.task == task and not run.exited]
        for session_id in affected:
            await self.stop(session_id)
        return affected

    async def stop_all(self) -> None:
        """Backend shutdown: stop every supervised headless agent."""
        for session_id in list(self._runs):
            await self.stop(session_id)

    # internals ---------------------------------------------------------------------
    def _enqueue_input(self, run: HeadlessRun, text: str) -> None:
        if not run.stdin_open or run.proc.stdin is None:
            return
        line = (text if text.endswith("\n") else text + "\n").encode("utf-8", errors="replace")
        run.proc.stdin.write(line)

    async def _watch(self, run: HeadlessRun, on_progress: Callable[[dict[str, Any]], Any] | None,
                     on_answer: Callable[[str], str] | None) -> None:
        try:
            assert run.proc.stdout is not None
            while True:
                line = await run.proc.stdout.readline()
                if not line:
                    break
                if on_progress is None:
                    continue
                try:
                    event = on_progress(line.decode("utf-8", errors="replace"))
                    if asyncio.iscoroutine(event):
                        event = await event
                except Exception:
                    log.exception("headless progress handler failed for run %s", run.run_id)
                    continue
            exit_code = await run.proc.wait()
        except asyncio.CancelledError:
            self._kill(run)
            raise
        except Exception:
            log.exception("headless watcher for run %s failed", run.run_id)
            exit_code = None
        finally:
            run.exited = True
            run.exit_code = exit_code if exit_code is not None else -1
            self._runs.pop(run.session_id, None)
            try:
                if run.proc.stdin is not None:
                    run.proc.stdin.close()
            except Exception:
                pass
        await self._report_exit(run)

    def _terminate(self, run: HeadlessRun) -> None:
        if run.proc.returncode is not None:
            return
        try:
            if sys.platform == "win32":
                run.proc.kill()
            else:
                os.killpg(os.getpgid(run.proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                run.proc.terminate()
            except ProcessLookupError:
                pass

    def _kill(self, run: HeadlessRun) -> None:
        if run.proc.returncode is not None:
            return
        try:
            if sys.platform == "win32":
                run.proc.kill()
            else:
                os.killpg(os.getpgid(run.proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                run.proc.kill()
            except ProcessLookupError:
                pass

    async def _report_exit(self, run: HeadlessRun) -> None:
        """Report the process's end through the same endpoint the launcher script uses."""
        engine = run.engine
        if engine is None:
            return
        try:
            await engine.agent_exited(run.task, run.role, run.run_id, run.exit_code if run.exit_code is not None else -1)
        except Exception:
            log.exception("headless exit report failed for run %s", run.run_id)