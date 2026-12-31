"""Terminal session / window / pane control on tmux, plus ttyd web terminals.

tmux is the multiplexer: one tmux session per task, one window per tab, one pane
inside the window running the agent. ttyd serves each tmux session as a browser
terminal (web_url), started lazily on first use.

The module keeps the historical names (ZellijService / ZellijError / PaneInfo) as
aliases so existing imports keep working; the service is tmux underneath
(issue 2-Solution/aipc#1000).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import urlparse

from ..config import ZellijConfig
from .. import diagnostics
from .process import (ProcessError, clean_env, resolve_executable, run, spawn_detached,
                      spawn_hidden_console)

# Kept name for the service's errors (issue #1000: zellij -> tmux, name kept to
# avoid touching every call site that catches it).
ZellijError = RuntimeError

# tmux 1.8 is the floor: `has-session -t =NAME` and `#{pane_dead}` exist since then.
MIN_VERSION = (1, 8)

# Session states reported by session_state().
RUNNING = "running"
EXITED = "exited"

# ttyd web terminal ports (compose publishes 8770-8779).
_WEB_PORT_START = 8770
_WEB_PORT_END = 8779

# Screen polling interval for the `subscribe` stream (tmux has no push events).
_SUBSCRIBE_INTERVAL = 1.0


def version_supported(version: str | None) -> bool:
    match = re.search(r"(\d+)\.(\d+)", version or "")
    return match is not None and tuple(map(int, match.groups())) >= MIN_VERSION


@dataclass
class PaneInfo:
    pane_id: str  # tmux pane id, e.g. %3
    tab_id: int  # window index within the session
    tab_name: str
    exited: bool
    exit_status: int | None
    command: str | None


class TmuxService:
    def __init__(self, config: ZellijConfig) -> None:
        self.config = config
        # tmux session name -> ttyd process serving it
        self._web_servers: dict[str, asyncio.subprocess.Process] = {}
        # tmux session name -> assigned ttyd port
        self._assigned_ports: dict[str, int] = {}

    # detection ---------------------------------------------------------------------
    def executable(self) -> str | None:
        return resolve_executable(self.config.command)

    async def version(self) -> str | None:
        exe = self.executable()
        if not exe:
            return None
        try:
            result = await run([exe, "-V"], timeout=15)
        except ProcessError:
            return None
        return (result.stdout or result.stderr).strip()

    async def require_subscribe_support(self) -> None:
        version = await self.version()
        if not version_supported(version):
            found = version or "unavailable"
            raise ZellijError(f"The embedded terminal requires tmux 1.8 or newer (found {found})")

    def shell_command(self) -> list[str]:
        """Shell used to run generated launcher scripts inside tabs."""
        if self.config.shell:
            return [self.config.shell]
        if sys.platform == "win32":
            for candidate in ("pwsh", "powershell"):
                if resolve_executable(candidate):
                    return [candidate]
            return ["powershell"]
        return ["sh"]

    # low level ---------------------------------------------------------------------
    async def _tmux(self, *args: str, timeout: float = 30.0):
        exe = self.executable()
        if not exe:
            raise ZellijError("tmux executable not found (configure zellij.command, which names the terminal multiplexer)")
        return await run([exe, *args], timeout=timeout)

    @staticmethod
    def _session_missing(detail: str) -> bool:
        lowered = detail.lower()
        return "can't find" in lowered or "no such" in lowered or "failed to connect" in lowered

    async def session_state(self, name: str) -> str | None:
        """RUNNING when tmux knows the session, None otherwise.

        tmux has no persisted "exited" state - a session is either running or gone -
        so EXITED is never reported here (callers treat None like "not running")."""
        result = await self._tmux("has-session", "-t", f"={name}")
        if result.ok:
            return RUNNING
        return None

    async def list_sessions(self) -> list[str]:
        result = await self._tmux("list-sessions", "-F", "#{session_name}")
        if not result.ok:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    async def session_exists(self, name: str) -> bool:
        return await self.session_state(name) == RUNNING

    async def ensure_session(self, name: str) -> bool:
        diagnostics.event('zellij.session.requested', session=name)
        try:
            created = await self._ensure_session(name)
        except Exception:
            diagnostics.log.exception('zellij.session.failed', extra={'details': {'session': name}})
            raise
        diagnostics.event('zellij.session.ready', session=name, created=created)
        return created

    async def _ensure_session(self, name: str) -> bool:
        """Create the tmux session if needed. Returns True when newly created."""
        if await self.session_exists(name):
            return False
        exe = self.executable()
        if not exe:
            raise ZellijError("tmux executable not found (configure zellij.command, which names the terminal multiplexer)")
        try:
            process = await asyncio.create_subprocess_exec(
                exe, "new-session", "-d", "-s", name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ZellijError(f"Could not start tmux session {name}: {exc}") from exc
        for _ in range(40):
            if await self.session_exists(name):
                return True
            if process.returncode not in (None, 0):
                raise ZellijError(f"tmux exited with code {process.returncode} before creating session {name}")
            await asyncio.sleep(0.25)
        raise ZellijError(f"tmux session {name} did not appear within 10s")

    async def open_window(self, session: str, tab_name: str | None = None) -> None:
        """Open an interactive terminal window attached to `session`.

        On Windows this opens a console running `tmux attach`; elsewhere the browser
        terminal (web_url) is the way in - raise with the hint, like before."""
        if sys.platform != "win32":
            web = self.web_url(session)
            hint = f" or open the web terminal: {web}" if web else ""
            raise ZellijError(
                f"Opening a terminal window is only supported on Windows; run: {self.attach_command(session)}{hint}"
            )
        exe = self.executable()
        if not exe:
            raise ZellijError("tmux executable not found (configure zellij.command, which names the terminal multiplexer)")
        if tab_name:
            await self.focus_tab(session, tab_name)
        try:
            await spawn_detached(["cmd", "/c", "start", "/max", "", exe, "attach", session], breakaway_from_job=True)
        except OSError as exc:
            raise ZellijError(f"Could not open a terminal window for {session}: {exc}") from exc

    async def list_panes(self, session: str) -> list[PaneInfo]:
        result = await self._tmux(
            "list-panes", "-a", "-s", "-t", f"={session}",
            "-F", "#{session_name}|#{window_index}|#{window_name}|#{pane_id}|#{pane_dead}|#{pane_dead_status}|#{pane_current_command}",
        )
        if not result.ok:
            detail = (result.stderr or result.stdout).strip()
            if self._session_missing(detail):
                return []
            raise ZellijError(f"list-panes failed for {session}: {detail}")
        panes = []
        for line in result.stdout.splitlines():
            parts = line.split("|")
            if len(parts) < 7 or parts[0] != session:
                continue
            _, window_index, window_name, pane_id, dead, dead_status, command = parts[:7]
            panes.append(
                PaneInfo(
                    pane_id=pane_id,
                    tab_id=int(window_index) if window_index.lstrip("-").isdigit() else -1,
                    tab_name=window_name,
                    exited=dead == "1",
                    exit_status=int(dead_status) if dead_status.lstrip("-").isdigit() else None,
                    command=command or None,
                )
            )
        return panes

    async def new_tab(self, session: str, name: str, cwd: Path, command: list[str] | None = None) -> tuple[int, str | None]:
        """Create a window (tab), optionally running a command. Returns (window_index, pane_id).

        The new window is created detached (-d) so it never steals the terminal a
        human might have attached, and it keeps running after its command exits only
        as long as tmux keeps the window; `remain-on-exit` is off by default, so a
        command that exits closes its window - same lifecycle as before."""
        args = ["new-window", "-d", "-t", f"={session}", "-n", name, "-c", str(cwd)]
        if command:
            args += ["--", *command]
        result = await self._tmux(*args)
        if not result.ok:
            raise ZellijError(f"new-window failed: {(result.stderr or result.stdout).strip()}")
        # tmux prints the new window's id (@N); resolve it to a window index.
        tab_id = -1
        match = re.search(r"@(\d+)", (result.stdout or "").strip())
        if match:
            info = await self._tmux("list-windows", "-t", f"={session}", "-F", "#{window_index}|#{window_id}")
            if info.ok:
                for line in info.stdout.splitlines():
                    parts = line.split("|")
                    if len(parts) == 2 and parts[1] == f"@{match.group(1)}" and parts[0].isdigit():
                        tab_id = int(parts[0])
                        break
        pane_id = None
        for _ in range(12):
            if tab_id < 0:
                tab_id = await self.tab_id_by_name(session, name)
            if tab_id >= 0:
                for pane in await self.list_panes(session):
                    if pane.tab_id == tab_id:
                        pane_id = pane.pane_id
                        break
            if pane_id:
                break
            await asyncio.sleep(0.25)
        if pane_id is None:
            diagnostics.event('zellij.tab.paneless', session=session, tab=name, tabId=tab_id)
        return tab_id, pane_id

    async def tab_id_by_name(self, session: str, name: str) -> int:
        """Highest window index carrying `name` (windows are created in order), or -1."""
        result = await self._tmux("list-windows", "-t", f"={session}", "-F", "#{window_index}|#{window_name}")
        if not result.ok:
            return -1
        best = -1
        for line in result.stdout.splitlines():
            parts = line.split("|", 1)
            if len(parts) == 2 and parts[1].strip() == name and parts[0].isdigit():
                best = max(best, int(parts[0]))
        return best

    async def pane_for_tab(self, session: str, tab_id: int) -> str | None:
        try:
            for pane in await self.list_panes(session):
                if pane.tab_id == tab_id:
                    return pane.pane_id
        except ZellijError:
            return None
        return None

    async def pane_state(self, session: str, pane_id: str) -> PaneInfo | None:
        for pane in await self.list_panes(session):
            if pane.pane_id == pane_id:
                return pane
        return None

    @staticmethod
    def _target(session: str, pane_id: str) -> str:
        return pane_id if pane_id.startswith("%") else f"{session}:{pane_id}"

    async def screen(self, session: str, pane_id: str) -> list[str]:
        """The pane's current viewport, one string per row."""
        result = await self._tmux("capture-pane", "-p", "-t", self._target(session, pane_id))
        if not result.ok:
            raise ZellijError(f"capture-pane failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout.splitlines()

    async def write_line(self, session: str, pane_id: str, text: str) -> None:
        """Type a single line into a pane and press Enter."""
        target = self._target(session, pane_id)
        result = await self._tmux("send-keys", "-t", target, "-l", text)
        if not result.ok:
            raise ZellijError(f"send-keys failed: {(result.stderr or result.stdout).strip()}")
        result = await self._tmux("send-keys", "-t", target, "Enter")
        if not result.ok:
            raise ZellijError(f"send-keys Enter failed: {(result.stderr or result.stdout).strip()}")

    async def subscribe(self, session: str, pane_id: str) -> AsyncIterator[bytes]:
        """Stream the rendered output of one pane as NDJSON pane_update events.

        tmux has no push event stream, so the pane is captured once a second and a
        frame is emitted when its content changed (plus the first frame)."""
        exe = self.executable()
        if not exe:
            yield (json.dumps({"event": "error", "message": "tmux executable not found"}) + "\n").encode()
            return
        target = self._target(session, pane_id)
        last: list[str] | None = None
        try:
            while True:
                try:
                    result = await run([exe, "capture-pane", "-p", "-t", target], timeout=15)
                except ProcessError as exc:
                    yield (json.dumps({"event": "error", "message": str(exc)}) + "\n").encode()
                    return
                if not result.ok:
                    message = (result.stderr or result.stdout).strip() or "capture-pane failed"
                    yield (json.dumps({"event": "error", "message": message}) + "\n").encode()
                    return
                rows = result.stdout.splitlines()
                if rows != last:
                    last = rows
                    yield (json.dumps({"event": "pane_update", "viewport": rows}) + "\n").encode()
                await asyncio.sleep(_SUBSCRIBE_INTERVAL)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def parse_pane_update(line: bytes) -> list[str] | None:
        """Rendered viewport rows from one NDJSON line, or None for anything else."""
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(event, dict) or event.get("event") != "pane_update":
            return None
        viewport = event.get("viewport")
        return viewport if isinstance(viewport, list) else None

    async def focus_tab(self, session: str, tab_name: str) -> None:
        await self._tmux("select-window", "-t", f"={session}:{tab_name}")

    async def kill_session(self, name: str) -> None:
        """Kill and forget a whole session (windows and panes included)."""
        await self._stop_web_server(name)
        result = await self._tmux("kill-session", "-t", f"={name}")
        if not result.ok:
            detail = (result.stderr or result.stdout).strip()
            if not self._session_missing(detail):
                raise ZellijError(f"Could not kill tmux session {name}: {detail}")

    async def close_tab(self, session: str, tab_id: int) -> None:
        if tab_id < 0:
            raise ZellijError("Cannot stop an agent without a known tab ID")
        result = await self._tmux("kill-window", "-t", f"={session}:{tab_id}")
        if not result.ok:
            raise ZellijError(f"Could not stop agent tab {tab_id}: {result.stderr or result.stdout}")
        for _ in range(20):
            if not await self.session_exists(session):
                return
            if not any(p.tab_id == tab_id for p in await self.list_panes(session)):
                return
            await asyncio.sleep(0.1)
        raise ZellijError(f"Agent tab {tab_id} did not stop")

    # attaching ----------------------------------------------------------------------
    def attach_command(self, session: str) -> str:
        return f"tmux attach -t {shlex.quote(session)}"

    def web_url(self, session: str) -> str | None:
        """URL of a ttyd web terminal attached to `session`, started on first use."""
        if not self.config.web_client_enabled:
            return None
        port = self._web_port(session)
        if port is None:
            return None
        self._ensure_web_server(session, port)
        base = urlparse(self.config.web_client_base_url)
        host = base.hostname or "127.0.0.1"
        return f"http://{host}:{port}/"

    def _web_port(self, session: str) -> int | None:
        # Drop dead servers first so their ports come back.
        for name in [n for n, p in self._web_servers.items() if p.returncode is not None]:
            del self._web_servers[name]
            self._assigned_ports.pop(name, None)
        if session in self._assigned_ports:
            return self._assigned_ports[session]
        used = set(self._assigned_ports.values())
        for offset in range(_WEB_PORT_END - _WEB_PORT_START + 1):
            port = _WEB_PORT_START + offset
            if port not in used:
                self._assigned_ports[session] = port
                return port
        return None

    def _ensure_web_server(self, session: str, port: int) -> None:
        existing = self._web_servers.get(session)
        if existing is not None and existing.returncode is None:
            return
        ttyd = resolve_executable("ttyd")
        if not ttyd:
            return
        # -i 0.0.0.0: the container's published ports forward to the container's eth0
        # address, so a loopback-only bind is unreachable from outside (the Docker
        # network is LAN-internal; basic auth via AGENTFLOW_TTYD_USER/PASS gates access)
        argv = [ttyd, "-p", str(port), "-i", "0.0.0.0", "-W", "--", "tmux", "attach", "-t", session]
        user = os.environ.get("AGENTFLOW_TTYD_USER")
        password = os.environ.get("AGENTFLOW_TTYD_PASS")
        if user and password:
            argv[1:1] = ["-c", f"{user}:{password}"]
        env = clean_env()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(self._spawn_ttyd(argv, env, session))
        else:
            asyncio.run(self._spawn_ttyd(argv, env, session))

    async def _spawn_ttyd(self, argv: list[str], env: dict[str, str], session: str) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return
        self._web_servers[session] = process

    async def _stop_web_server(self, session: str) -> None:
        process = self._web_servers.pop(session, None)
        self._assigned_ports.pop(session, None)
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


# Historical names, kept so existing imports and code read naturally (issue #1000).
ZellijService = TmuxService