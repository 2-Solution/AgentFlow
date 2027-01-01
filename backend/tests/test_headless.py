"""Headless agent runs: the harness CLI runs as a supervised subprocess without a
terminal; progress and question answers flow through the engine, not a pane."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import inspect, select

from agentflow.database.models import AgentSession, NodeRun, Task
from agentflow.harnesses.claude import ClaudeAdapter
from agentflow.services.git_workspace import CreatedWorktree
from agentflow.services.headless import HeadlessSupervisor
from agentflow.workflow import default_workflow as wf
from agentflow.workflow.engine import WorkflowError
from agentflow.workflow.models import CreateTaskRequest
from agentflow.workflow.states import NodeState

from test_chat import eventually  # noqa: F401 - fixture
from test_decision_questions import ask  # noqa: F401 - fixture
from test_workflow_safety import SHA, add_run, add_session, client, engine, task_state  # noqa: F401 - fixture


# ------------------------------------------------------------------------------ the adapter contract

def adapter():
    from agentflow.config import HarnessConfig
    return ClaudeAdapter("claude", HarnessConfig(type="claude", command="claude", display_name="Claude Code"))


@pytest.mark.asyncio
async def test_a_new_task_defaults_to_headless_and_ships_in_the_summary(engine, tmp_path, monkeypatch):
    """Headless is the standard: a task created without an executionMode runs its agents
    without a terminal. The shared fixture's task is pinned to terminal (it models a task
    created before the default changed), so this creates one through the engine."""
    engine.git.inspect_repository = AsyncMock(
        return_value=SimpleNamespace(root=str(tmp_path), path=str(tmp_path)))
    engine.git.create_worktree = AsyncMock(
        return_value=CreatedWorktree(branch="agent/DEF-1"))
    engine.zellij.ensure_session = AsyncMock(return_value=False)
    monkeypatch.setattr("agentflow.workflow.engine.build_jira_service", lambda _config: None)
    snapshot = await engine.create_task(CreateTaskRequest(
        jiraKey="DEF-1", repositoryPath=str(tmp_path), baseBranch="main"))
    assert snapshot["executionMode"] == "headless"
    assert len(engine.headless) == 0  # creating a headless task must not start any agent yet


def test_an_existing_database_gains_the_columns(engine):
    from sqlalchemy import inspect

    tasks = {column["name"] for column in inspect(engine.db.engine).get_columns("tasks")}
    sessions = {column["name"] for column in inspect(engine.db.engine).get_columns("agent_sessions")}
    assert "execution_mode" in tasks
    assert "headless_pid" in sessions


def test_claude_builds_a_headless_launch_with_a_fresh_session_id():
    launch = adapter().build_headless_launch(model="m", reasoning=None, prompt="p")
    assert launch.argv[1:7] == ["-p", "--output-format", "stream-json", "--verbose", "--model", "m"]
    assert launch.argv[7] == "--session-id"
    assert launch.argv[8] == launch.harness_session_id
    assert launch.harness_session_id is not None


def test_claude_resumes_a_headless_conversation_by_id():
    launch = adapter().build_headless_launch(model=None, reasoning=None, prompt="p", resume_session_id="sid")
    assert "--resume" in launch.argv and "sid" in launch.argv
    assert "--session-id" not in launch.argv
    assert launch.harness_session_id == "sid"


def test_claude_parses_stream_json_events():
    adapter_instance = adapter()
    assert adapter_instance.parse_headless_line('{"type":"system","subtype":"init","session_id":"s-1"}') == {"session_id": "s-1"}
    assert adapter_instance.parse_headless_line('{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}') == {"text": "hi"}
    assert adapter_instance.parse_headless_line("not json at all") is None
    assert adapter_instance.parse_headless_line('{"type":"result","subtype":"success"}') is None


def test_claude_shapes_an_answer_as_a_stream_json_user_message():
    payload = json.loads(adapter().headless_answer_line("Gradual"))
    assert payload == {"type": "user", "message": {"role": "user", "content": "Gradual"}}


# ------------------------------------------------------------------------------ answer delivery

@pytest.mark.asyncio
async def test_an_answer_to_a_headless_agent_goes_to_its_stdin_not_a_pane(engine):
    run_id = add_run(engine, wf.IMPLEMENTER)
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        agent = AgentSession(task_id=task.id, role="implementer", harness="claude",
                             zellij_tab_name="Implementer", current_run_id=run_id, headless_pid=4242)
        session.add(agent)
        session.flush()
        session_id = agent.id
    question = await ask(engine, run_id, {"message": "Which rollout?", "choices": ["Gradual", "All at once"]})

    received: list[str] = []
    engine.harnesses.get = lambda key: adapter()
    engine.headless.get = lambda sid: SimpleNamespace(exited=False, session_id=sid)

    async def send(sid, text):
        received.append(text)

    engine.headless.send = send
    await engine.answer_question("TEST-1", question["uid"], path=[0])
    assert received == [adapter().headless_answer_line("Gradual")]
    engine.zellij.write_line.assert_not_awaited()
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.RUNNING


@pytest.mark.asyncio
async def test_a_headless_task_question_is_shown_in_the_ui_until_it_is_answered(engine):
    """Questions always surface in the UI, no matter how the agent runs. A question from a
    headless agent is actionable in the snapshot, and after the answer it stays in the
    snapshot (answered) instead of disappearing from the record."""
    run_id = add_run(engine, wf.IMPLEMENTER)
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        task.execution_mode = "headless"
        agent = AgentSession(task_id=task.id, role="implementer", harness="claude",
                             zellij_tab_name="Implementer", current_run_id=run_id, headless_pid=4242)
        session.add(agent)
    question = await ask(engine, run_id, {"message": "Which rollout?", "choices": ["Gradual", "All at once"]})
    assert question["actionable"] is True
    assert question["answered"] is False
    open_questions = [q for q in engine.snapshot("TEST-1")["questions"] if q["actionable"]]
    assert [q["uid"] for q in open_questions] == [question["uid"]]

    engine.harnesses.get = lambda key: adapter()
    engine.headless.get = lambda sid: SimpleNamespace(exited=False, session_id=sid)
    engine.headless.send = AsyncMock()
    await engine.answer_question("TEST-1", question["uid"], path=[0])

    snapshot = engine.snapshot("TEST-1")
    answered = [q for q in snapshot["questions"] if q["uid"] == question["uid"]]
    assert answered[0]["answered"] is True
    assert answered[0]["actionable"] is False


@pytest.mark.asyncio
async def test_a_terminal_task_question_is_shown_in_the_ui_until_it_is_answered(engine):
    """The same display guarantee for terminal-mode tasks: actionable in the snapshot,
    answered questions stay in the record."""
    run_id = add_run(engine, wf.IMPLEMENTER)  # fixture task is execution_mode="terminal"
    add_session(engine, run_id)
    engine.zellij.pane_state.return_value = SimpleNamespace(exited=False)
    question = await ask(engine, run_id, {"message": "Which database?", "choices": ["Postgres", "SQLite"]})
    assert question["actionable"] is True
    assert [q["uid"] for q in engine.snapshot("TEST-1")["questions"] if q["actionable"]] == [question["uid"]]

    engine.harnesses.get = lambda key: adapter()
    await engine.answer_question("TEST-1", question["uid"], path=[0])

    answered = [q for q in engine.snapshot("TEST-1")["questions"] if q["uid"] == question["uid"]]
    assert answered[0]["answered"] is True
    assert answered[0]["actionable"] is False


@pytest.mark.asyncio
async def test_answering_a_headless_agent_that_is_gone_is_a_conflict(engine):
    run_id = add_run(engine, wf.IMPLEMENTER)
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        agent = AgentSession(task_id=task.id, role="implementer", harness="claude",
                             zellij_tab_name="Implementer", current_run_id=run_id, headless_pid=4242)
        session.add(agent)
    question = await ask(engine, run_id, {"message": "Still there?", "choices": ["Yes"]})
    engine.harnesses.get = lambda key: adapter()
    engine.headless.get = lambda sid: None
    with pytest.raises(WorkflowError, match="no longer running"):
        await engine.answer_question("TEST-1", question["uid"], "Yes")
    engine.zellij.write_line.assert_not_awaited()


# ------------------------------------------------------------------------------ the launch path

@pytest.fixture
def headless_launching(engine):
    """A task switched to headless mode whose agents launch through the supervisor."""
    from agentflow.config import HarnessConfig
    from agentflow.harnesses.registry import HarnessRegistry

    registry = HarnessRegistry(engine.config)
    registry.capabilities = {key: SimpleNamespace(enabled=True, available=True, message=None,
                                                  display_name=config.display_name or key)
                             for key, config in engine.config.harnesses.items()}
    engine.harnesses = registry
    started: list[dict] = []
    real_start = HeadlessSupervisor.start

    async def fake_start(**kwargs):
        started.append(kwargs)
        return SimpleNamespace(session_id=kwargs["session_id"], proc=SimpleNamespace(pid=4321), exited=False)

    engine.headless.start = fake_start
    engine.headless.get = lambda sid: SimpleNamespace(exited=False, session_id=sid, proc=SimpleNamespace(pid=4321))
    engine.zellij.ensure_session = AsyncMock()
    engine.zellij.new_tab = AsyncMock()
    (engine.config.database_file.parent / "tree").mkdir(exist_ok=True)
    engine.set_mode = None
    return SimpleNamespace(engine=engine, started=started, registry=registry, real_start=real_start)


@pytest.mark.asyncio
async def test_a_headless_task_launches_without_touching_zellij(headless_launching):
    engine = headless_launching.engine
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        task.execution_mode = "headless"
        engine._node(task, wf.IMPLEMENTER).state = NodeState.READY
    await engine.run_node("TEST-1", wf.IMPLEMENTER)

    assert headless_launching.started, "the supervisor was never asked to start a process"
    launch = headless_launching.started[0]
    assert launch["argv"][1:3] == ["-p", "--output-format"]
    assert launch["argv"][-1] == "--verbose" or "--verbose" in launch["argv"]
    assert launch["env"]["AGENTFLOW_RUN"].isdigit()
    engine.zellij.new_tab.assert_not_awaited()
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.RUNNING
    snapshot = engine.snapshot("TEST-1")
    assert snapshot["executionMode"] == "headless"
    headless_sessions = [s for s in snapshot["sessions"] if s["role"] == "implementer"]
    assert headless_sessions and headless_sessions[0]["status"] == "running"


@pytest.mark.asyncio
async def test_switching_back_to_terminal_stops_headless_agents(headless_launching):
    engine = headless_launching.engine
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        task.execution_mode = "headless"
    stopped: list[str] = []

    async def fake_stop_task(jira_key):
        stopped.append(jira_key)
        with engine.db.session() as session:
            agent = session.scalar(select(AgentSession).where(AgentSession.task_id ==
                              engine._load_task(session, "TEST-1").id))
            return [agent.id] if agent else []

    engine.headless.stop_task = fake_stop_task
    snapshot = await engine.set_execution_mode("TEST-1", "terminal")
    assert stopped == ["TEST-1"]
    assert snapshot["executionMode"] == "terminal"


@pytest.mark.asyncio
async def test_an_unknown_execution_mode_is_rejected(headless_launching):
    with pytest.raises(WorkflowError) as raised:
        await headless_launching.engine.set_execution_mode("TEST-1", "cloud")
    assert raised.value.status_code == 422


def test_copilot_needs_headless_args_and_builds_the_launch():
    from agentflow.config import HarnessConfig
    from agentflow.harnesses.copilot import CopilotAdapter

    # Without headlessArgs the harness cannot run unattended: fail loudly instead of
    # launching a process that would hang on an approval prompt.
    plain = CopilotAdapter("copilot", HarnessConfig(type="copilot", command="copilot", display_name="Copilot"))
    assert plain.build_headless_launch(model=None, reasoning=None, prompt="p") is None

    config = HarnessConfig(type="copilot", command="copilot", display_name="Copilot",
                           headless_args=["--allow-all"], headless_env={"COPILOT_HOME": "/tmp/copilot"})
    adapter = CopilotAdapter("copilot", config)
    launch = adapter.build_headless_launch(model="gpt-5", reasoning="high", prompt="p")
    assert launch is not None
    assert "--allow-all" in launch.argv
    assert "--session-id" in launch.argv
    assert launch.argv[launch.argv.index("--session-id") + 1] == launch.harness_session_id
    assert launch.env["COPILOT_HOME"] == "/tmp/copilot"
    resumed = adapter.build_headless_launch(model=None, reasoning=None, prompt="p", resume_session_id="sid")
    assert "--resume" in resumed.argv and "sid" in resumed.argv
    assert "--session-id" not in resumed.argv
    assert resumed.harness_session_id == "sid"


def test_copilot_headless_output_is_plain_text():
    from agentflow.config import HarnessConfig
    from agentflow.harnesses.copilot import CopilotAdapter

    adapter = CopilotAdapter("copilot", HarnessConfig(type="copilot", command="copilot", display_name="Copilot"))
    assert adapter.parse_headless_line("thinking about it") == {"text": "thinking about it"}
    assert adapter.parse_headless_line("   ") is None
    assert adapter.headless_answer_line("yes") == "yes"


@pytest.mark.asyncio
async def test_a_headless_copilot_task_launches_with_the_configured_args(headless_launching):
    engine = headless_launching.engine
    from agentflow.config import HarnessConfig

    engine.config.harnesses["claude"] = HarnessConfig(type="copilot", command="copilot", display_name="Copilot",
                                                      headless_args=["--allow-all"])
    engine.harnesses = type(engine.harnesses)(engine.config)
    engine.harnesses.capabilities = {key: SimpleNamespace(enabled=True, available=True, message=None,
                                                          display_name=config.display_name or key)
                                     for key, config in engine.config.harnesses.items()}
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        task.execution_mode = "headless"
        engine._node(task, wf.IMPLEMENTER).state = NodeState.READY
    await engine.run_node("TEST-1", wf.IMPLEMENTER)

    assert headless_launching.started, "the supervisor was never asked to start a process"
    argv = headless_launching.started[0]["argv"]
    assert "--allow-all" in argv
    assert "--session-id" in argv
    engine.zellij.new_tab.assert_not_awaited()
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.RUNNING


@pytest.mark.asyncio
async def test_a_harness_without_headless_mode_fails_the_launch(headless_launching):
    """The default registry adapter for a generic harness has no headless mode: the node
    fails with a clear message instead of starting a process."""
    engine = headless_launching.engine
    from agentflow.config import HarnessConfig
    from agentflow.harnesses.generic_cli import GenericCliAdapter

    engine.config.harnesses["claude"] = HarnessConfig(type="generic-cli", command="claude")
    engine.harnesses = type(engine.harnesses)(engine.config)
    engine.harnesses.capabilities = {key: SimpleNamespace(enabled=True, available=True, message=None,
                                                          display_name=config.display_name or key)
                                     for key, config in engine.config.harnesses.items()}
    with engine.db.session() as session:
        task = engine._load_task(session, "TEST-1")
        task.execution_mode = "headless"
        engine._node(task, wf.IMPLEMENTER).state = NodeState.READY
    await engine.run_node("TEST-1", wf.IMPLEMENTER)
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.FAILED
    assert not headless_launching.started


# ------------------------------------------------------------------------------ the supervisor

@pytest.mark.asyncio
async def test_the_supervisor_streams_progress_and_reports_the_exit():
    supervisor = HeadlessSupervisor()
    events: list[dict] = []
    exits: list[tuple] = []

    class FakeEngine:
        async def agent_exited(self, jira_key, role, run_id, exit_code):
            exits.append((jira_key, role, run_id, exit_code))

    # The child stands in for the CLI: an init line, then it stays alive for as long as
    # the supervisor keeps its stdin open (exactly what the real CLIs do). The test stops
    # it explicitly, like a task cancel or a mode switch would.
    script = "\n".join([
        "import json, sys, time",
        "sys.stdout.write(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-9'}) + chr(10))",
        "sys.stdout.flush()",
        "deadline = time.monotonic() + 20",
        "while time.monotonic() < deadline:",
        "    line = sys.stdin.readline()",
        "    if not line:",
        "        break",
        "    sys.stdout.write(json.dumps({'type': 'assistant', 'message': {'role': 'assistant',",
        "        'content': [{'type': 'text', 'text': 'echo: ' + line.strip()}]}}) + chr(10))",
        "    sys.stdout.flush()",
    ]) + "\n"

    def on_progress(text):
        # The supervisor hands the raw stdout line to its progress hook; the engine's
        # callback parses it with its harness adapter before recording anything.
        events.append(adapter().parse_headless_line(text))

    async def wait_progress(predicate, timeout=5.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.05)

    run = await supervisor.start(
        argv=[__import__("sys").executable, "-c", script], env={}, cwd=Path("."), session_id=1,
        task="TEST-1", role="implementer", run_id=7, engine=FakeEngine(),
        on_progress=on_progress, on_answer=lambda text: text, initial_input="hello")
    assert run.proc.pid
    await wait_progress(lambda: any(isinstance(e, dict) and e.get("session_id") == "s-9" for e in events))
    assert supervisor.get(1) is run, "the run must still be registered while the agent works"
    await supervisor.send(1, "Gradual")
    await wait_progress(lambda: any(isinstance(e, dict) and "echo: Gradual" in (e.get("text") or "") for e in events))
    await supervisor.stop(1)
    await wait_progress(lambda: exits and exits[0][3] is not None)
    assert supervisor.get(1) is None
    assert len(supervisor) == 0