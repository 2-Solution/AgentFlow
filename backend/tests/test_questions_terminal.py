import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select, text

from agentflow.config import Config, ZellijConfig
from agentflow.database.database import Database
from agentflow.database.models import AgentQuestion, Task
from agentflow.services.process import spawn_detached, spawn_hidden_console
from agentflow.services.terminals import ZellijError, ZellijService
from agentflow.workflow.models import QuestionAnswerRequest, QuestionRequest
from agentflow.cli.flowctl import build_parser


def test_question_choices_and_single_line_reply_validation():
    question = QuestionRequest(
        role="architect",
        message="  Which rollout?  ",
        choices=[" Gradual ", "All at once"],
    )
    assert question.message == "Which rollout?"
    assert question.choices == ["Gradual", "All at once"]
    assert QuestionAnswerRequest(answer="  Gradual ").answer == "Gradual"

    with pytest.raises(ValueError):
        QuestionAnswerRequest(answer="one line\nanother line")
    with pytest.raises(ValueError):
        QuestionRequest(role="architect", message="Pick", choices=["Same", "same"])


def test_flowctl_question_accepts_repeatable_choice_options():
    args = build_parser().parse_args([
        "question", "--message", "Which rollout?", "--choice", "Gradual", "--choice", "All at once"
    ])
    assert args.choice == ["Gradual", "All at once"]


def test_existing_question_rows_receive_uids_and_response_fields(tmp_path):
    config = Config.model_validate({
        "app": {"dataDirectory": str(tmp_path), "databasePath": str(tmp_path / "legacy.db")},
    })
    database = Database(config.database_file)
    database.create_all()
    with database.session() as session:
        task = Task(
            jira_key="LEGACY-1",
            repository_path=str(tmp_path),
            repository_root=str(tmp_path),
            base_branch="main",
            branch_name="agent/LEGACY-1",
            worktree_path=str(tmp_path / "tree"),
            zellij_session_name="agentflow-LEGACY-1",
            task_dir=str(tmp_path / "tasks" / "LEGACY-1"),
            current_sha="a" * 40,
            max_review_iterations=1,
        )
        session.add(task)
        session.flush()
        task_id = task.id

    with database.engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX IF EXISTS ix_agent_questions_uid")
        connection.exec_driver_sql("ALTER TABLE agent_questions RENAME TO agent_questions_new")
        connection.exec_driver_sql(
            "CREATE TABLE agent_questions ("
            "id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, node_run_id INTEGER, "
            "role VARCHAR(64) NOT NULL, message TEXT NOT NULL, answered BOOLEAN NOT NULL DEFAULT 0, "
            "created_at DATETIME NOT NULL, answered_at DATETIME)"
        )
        connection.execute(
            text("INSERT INTO agent_questions (id, task_id, role, message, created_at) "
                 "VALUES (1, :task_id, 'architect', 'Legacy question', CURRENT_TIMESTAMP)"),
            {"task_id": task_id},
        )
        connection.exec_driver_sql("DROP TABLE agent_questions_new")

    database.create_all()
    try:
        with database.session() as session:
            question = session.scalar(select(AgentQuestion).where(AgentQuestion.id == 1))
            assert question is not None
            assert UUID(question.uid)
            assert question.choices == []
            assert question.answer is None
    finally:
        database.engine.dispose()


@pytest.mark.asyncio
async def test_embedded_terminal_requires_tmux_18_or_newer():
    service = ZellijService(ZellijConfig())
    service.version = AsyncMock(return_value="tmux 1.7")
    with pytest.raises(ZellijError, match="requires tmux 1.8"):
        await service.require_subscribe_support()

    service.version.return_value = "tmux 3.4"
    await service.require_subscribe_support()


@pytest.mark.asyncio
async def test_ensure_session_reports_process_start_errors(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    service.session_state = AsyncMock(return_value=None)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        AsyncMock(side_effect=PermissionError("access denied")),
    )

    with pytest.raises(ZellijError, match="Could not start tmux session agentflow-TEST-1: access denied"):
        await service.ensure_session("agentflow-TEST-1")


@pytest.mark.asyncio
async def test_ensure_session_starts_a_missing_session(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    service.session_state = AsyncMock(return_value=None)
    service.session_exists = AsyncMock(return_value=True)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    spawn = AsyncMock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    assert await service.ensure_session("agentflow-TEST-1") is True
    spawn.assert_awaited_once()
    assert spawn.await_args.args[:4] == ("tmux", "new-session", "-d", "-s")


@pytest.mark.asyncio
async def test_ensure_session_reports_early_tmux_exit(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    service.session_state = AsyncMock(return_value=None)
    service.session_exists = AsyncMock(return_value=False)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec",
        AsyncMock(return_value=SimpleNamespace(returncode=1)),
    )

    with pytest.raises(ZellijError, match="exited with code 1 before creating session agentflow-TEST-1"):
        await service.ensure_session("agentflow-TEST-1")


@pytest.mark.asyncio
async def test_ensure_session_keeps_a_running_session(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    service.session_exists = AsyncMock(return_value=True)
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    assert await service.ensure_session("agentflow-TEST-1") is False
    spawn.assert_not_awaited()


def test_headless_width_must_stay_above_the_clientless_default():
    with pytest.raises(ValueError):
        ZellijConfig.model_validate({"headlessCols": 50})


@pytest.mark.asyncio
async def test_open_window_focuses_the_tab_before_attaching_a_maximized_window(monkeypatch):
    monkeypatch.setattr("agentflow.services.terminals.sys.platform", "win32")
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    calls = []
    service.focus_tab = AsyncMock(side_effect=lambda *args: calls.append(("focus", *args)))
    spawn = AsyncMock(side_effect=lambda argv, **kwargs: calls.append(("spawn", argv, kwargs)))
    monkeypatch.setattr("agentflow.services.terminals.spawn_detached", spawn)

    await service.open_window("agentflow-TEST-1", "Architect")
    assert calls == [
        ("focus", "agentflow-TEST-1", "Architect"),
        ("spawn", ["cmd", "/c", "start", "/max", "", "tmux", "attach", "agentflow-TEST-1"],
         {"breakaway_from_job": True}),
    ]


@pytest.mark.asyncio
async def test_open_window_explains_manual_attach_off_windows(monkeypatch):
    monkeypatch.setattr("agentflow.services.terminals.sys.platform", "linux")
    service = ZellijService(ZellijConfig())

    with pytest.raises(ZellijError, match="tmux attach -t agentflow-TEST-1"):
        await service.open_window("agentflow-TEST-1")


@pytest.mark.asyncio
async def test_session_state_is_none_for_a_missing_session():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=False, stdout="", stderr="can't find session: X"))
    assert await service.session_state("agentflow-NOPE-1") is None
    assert await service.session_exists("agentflow-NOPE-1") is False

    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=True, stdout="", stderr=""))
    assert await service.session_state("agentflow-TEST-1") == "running"
    assert await service.session_exists("agentflow-TEST-1") is True


@pytest.mark.asyncio
async def test_kill_session_kills_the_tmux_session():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=True, stdout="", stderr=""))

    await service.kill_session("agentflow-TEST-1")
    assert [c.args for c in service._tmux.await_args_list] == [("kill-session", "-t", "=agentflow-TEST-1")]


@pytest.mark.asyncio
async def test_kill_session_tolerates_an_unknown_session():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=False, stdout="", stderr="can't find session: X"))

    await service.kill_session("agentflow-TEST-1")  # must not raise


@pytest.mark.asyncio
async def test_new_tab_resolves_the_window_index_and_pane(monkeypatch):
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(side_effect=[
        SimpleNamespace(ok=True, stdout="@7\n", stderr=""),                      # new-window
        SimpleNamespace(ok=True, stdout="3|@7\n", stderr=""),                    # list-windows
        SimpleNamespace(ok=True, stdout=(                                          # list-panes
            "agentflow-TEST-1|3|architect|%9|0||sh\n"), stderr=""),
    ])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    tab_id, pane_id = await service.new_tab("agentflow-TEST-1", "architect", Path("."), ["echo", "hi"])
    assert (tab_id, pane_id) == (3, "%9")
    args = service._tmux.await_args_list[0].args
    assert args[:4] == ("new-window", "-d", "-t", "=agentflow-TEST-1")
    assert args[-2:] == ("echo", "hi")


@pytest.mark.asyncio
async def test_list_panes_maps_dead_and_status(monkeypatch):
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=True, stderr="", stdout=(
        "agentflow-TEST-1|0|Tests|%5|0||sh\n"
        "agentflow-TEST-1|1|architect|%6|1|1|\n"
    )))

    panes = await service.list_panes("agentflow-TEST-1")
    assert [(p.pane_id, p.tab_id, p.exited, p.exit_status) for p in panes] == [
        ("%5", 0, False, None), ("%6", 1, True, 1),
    ]


@pytest.mark.asyncio
async def test_list_panes_returns_empty_for_a_missing_session():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=False, stdout="", stderr="can't find session"))
    assert await service.list_panes("agentflow-NOPE-1") == []


@pytest.mark.asyncio
async def test_write_line_types_then_enters():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=True, stdout="", stderr=""))

    await service.write_line("agentflow-TEST-1", "%6", "hello")
    assert [c.args for c in service._tmux.await_args_list] == [
        ("send-keys", "-t", "%6", "-l", "hello"),
        ("send-keys", "-t", "%6", "Enter"),
    ]


@pytest.mark.asyncio
async def test_screen_returns_capture_rows():
    service = ZellijService(ZellijConfig())
    service._tmux = AsyncMock(return_value=SimpleNamespace(ok=True, stdout="line1\nline2\n", stderr=""))
    assert await service.screen("agentflow-TEST-1", "%6") == ["line1", "line2"]


@pytest.mark.asyncio
async def test_parse_pane_update_extracts_viewport():
    line = json.dumps({"event": "pane_update", "viewport": ["a", "b"]}).encode()
    assert ZellijService.parse_pane_update(line) == ["a", "b"]
    assert ZellijService.parse_pane_update(b"not json") is None
    assert ZellijService.parse_pane_update(json.dumps({"event": "error"}).encode()) is None


@pytest.mark.asyncio
async def test_subscribe_emits_frames_on_change(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    frames = ["first\n", "first\n", "second\n"]
    calls = {"n": 0}

    async def fake_run(argv, **kwargs):
        frame = frames[min(calls["n"], len(frames) - 1)]
        calls["n"] += 1
        if calls["n"] > 3:
            raise asyncio.CancelledError()
        return SimpleNamespace(ok=True, stdout=frame, stderr="")

    monkeypatch.setattr("agentflow.services.terminals.run", fake_run)
    result = [item async for item in service.subscribe("agentflow-TEST-1", "%6")]

    viewports = [json.loads(item)["viewport"] for item in result]
    assert viewports == [["first"], ["second"]]


@pytest.mark.asyncio
async def test_subscribe_reports_a_failing_capture(monkeypatch):
    service = ZellijService(ZellijConfig())
    service.executable = lambda: "tmux"
    monkeypatch.setattr("agentflow.services.terminals.run",
                        AsyncMock(return_value=SimpleNamespace(ok=False, stdout="", stderr="can't find pane")))

    result = [item async for item in service.subscribe("agentflow-TEST-1", "%6")]
    assert json.loads(result[0])["event"] == "error"


@pytest.mark.asyncio
async def test_web_url_is_none_when_disabled():
    service = ZellijService(ZellijConfig())
    assert service.web_url("agentflow-TEST-1") is None


@pytest.mark.asyncio
async def test_web_url_assigns_ports_and_spawns_ttyd(monkeypatch):
    config = ZellijConfig.model_validate({"webClientEnabled": True,
                                          "webClientBaseUrl": "http://192.168.30.26:8766"})
    service = ZellijService(config)
    monkeypatch.setattr("agentflow.services.terminals.resolve_executable",
                        lambda name: "/usr/bin/ttyd" if name == "ttyd" else None)
    spawned = []

    async def fake_spawn(argv, **kwargs):
        spawned.append(argv)
        return SimpleNamespace(returncode=None)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    url = service.web_url("agentflow-TEST-1")
    assert url == "http://192.168.30.26:8770/"
    await asyncio.sleep(0)  # let the create_task land
    assert spawned and spawned[0][:6] == ["/usr/bin/ttyd", "-p", "8770", "-i", "127.0.0.1", "-W"]
    assert spawned[0][-4:] == ["--", "tmux", "attach", "-t", "agentflow-TEST-1"]

    # a second session gets the next free port, the first keeps its own
    url2 = service.web_url("agentflow-TEST-2")
    await asyncio.sleep(0)
    assert url2 == "http://192.168.30.26:8771/"
    # calling again reuses the existing server
    assert service.web_url("agentflow-TEST-1") == url
    assert len(spawned) == 2

@pytest.mark.asyncio
async def test_spawn_detached_can_break_away_from_the_hosting_job(monkeypatch):
    process = SimpleNamespace(returncode=None)
    create_process = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr("agentflow.services.process.sys.platform", "win32")

    result = await spawn_detached(["cmd", "/c", "start"], breakaway_from_job=True)

    assert result is process
    assert create_process.await_args.kwargs["creationflags"] == 0x00000200 | 0x00000008 | 0x01000000


@pytest.mark.asyncio
async def test_detached_process_can_keep_windows_console_association(monkeypatch):
    process = SimpleNamespace(returncode=None)
    create_process = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr("agentflow.services.process.sys.platform", "win32")

    result = await spawn_detached(["zellij", "attach"], detach_from_console=False)

    assert result is process
    assert create_process.await_args.kwargs["creationflags"] == 0x00000200


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="STARTUPINFO only exists on Windows")
async def test_spawn_hidden_console_hides_the_window_and_leaves_stdio_alone(monkeypatch):
    process = SimpleNamespace(returncode=None)
    create_exec = AsyncMock(return_value=process)
    create_shell = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", create_shell)

    assert await spawn_hidden_console(["zellij", "attach", "--create-background", "s"]) is process
    kwargs = create_exec.await_args.kwargs
    assert kwargs["creationflags"] == 0x00000010 | 0x00000200 | 0x01000000
    assert kwargs["startupinfo"].wShowWindow == 0
    # NUL std handles make zellij's first pane exit and take the server down with it.
    assert not {"stdin", "stdout", "stderr"} & kwargs.keys()

    await spawn_hidden_console('mode con: cols=200 lines=50 & "zellij" attach s')
    assert create_shell.await_args.args == ('mode con: cols=200 lines=50 & "zellij" attach s',)
