"""Per-task question modes ("auto" answers them - say yes to everything; "ask" waits for a
human; "pause" parks the workflow on a question) and the endpoint that chooses them."""

import asyncio
from types import SimpleNamespace

from agentflow.database.models import AgentQuestion, AgentSession
from agentflow.workflow import default_workflow as wf
from agentflow.workflow.states import NodeState

from test_chat import eventually  # noqa: F401 - fixture
from test_decision_questions import TREE, ask, waiting  # noqa: F401 - fixture
from test_workflow_safety import add_run, add_session, client, engine, task_state  # noqa: F401 - fixture


def test_the_mode_defaults_to_ask_and_ships_in_the_summary(engine, waiting):
    assert engine.snapshot("TEST-1")["questionMode"] == "ask"


def test_an_existing_database_gains_the_column(engine):
    """The column upgrade for an already-created tasks table."""
    from sqlalchemy import inspect

    columns = {column["name"] for column in inspect(engine.db.engine).get_columns("tasks")}
    assert "auto_answer" in columns


# ------------------------------------------------------------------------------ what gets answered

async def test_auto_answers_the_open_question_with_its_first_choice(engine, waiting):
    await ask(engine, waiting, {"message": "Which rollout?", "choices": ["Gradual", "All at once"]})
    snapshot = await engine.set_auto_answer("TEST-1", "auto")
    assert snapshot["questionMode"] == "auto"
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7", "Gradual")
    assert snapshot["questions"][0]["answer"] == "Gradual"
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.RUNNING


async def test_a_recommended_branch_is_preferred_over_the_first(engine, waiting):
    # The recommended branch has a follow-up question, so it is skipped; the first branch
    # without one wins.
    await ask(engine, waiting, TREE)
    engine.zellij.write_line.assert_not_awaited()
    await engine.set_auto_answer("TEST-1", "auto")
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7",
                                                      "2: Skip accounts with open invoices")


async def test_a_free_text_question_gets_a_plain_yes(engine, waiting):
    await ask(engine, waiting, {"message": "Anything else you want me to know?"})
    await engine.set_auto_answer("TEST-1", "auto")
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7", "yes")
    assert engine.snapshot("TEST-1")["questions"][0]["answer"] == "yes"


async def test_a_tree_whose_every_branch_needs_a_follow_up_falls_back_to_yes(engine, waiting):
    data = {"message": "Every path needs a follow-up?", "risk": "low", "choices": [
        {"label": "Branch one", "followUp": {"message": "How?", "choices": [{"label": "A"}, {"label": "B"}]}},
        {"label": "Branch two", "followUp": {"message": "When?", "choices": [{"label": "C"}, {"label": "D"}]}},
    ]}
    await ask(engine, waiting, data)
    await engine.set_auto_answer("TEST-1", "auto")
    assert engine.snapshot("TEST-1")["questions"][0]["answer"] == "other: yes"
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7", "other: yes")


async def test_a_question_asked_while_auto_is_on_is_answered_immediately(engine, waiting):
    await engine.set_auto_answer("TEST-1", "auto")
    question = await ask(engine, waiting, {"message": "Late question?", "choices": ["Sure", "No"]})
    assert question["answered"] is True
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7", "Sure")
    assert task_state(engine, wf.IMPLEMENTER) == NodeState.RUNNING


async def test_switching_back_to_ask_leaves_new_questions_open(engine, waiting):
    await ask(engine, waiting, {"message": "Which rollout?", "choices": ["Gradual", "All at once"]})
    await engine.set_auto_answer("TEST-1", "auto")
    assert engine.zellij.write_line.await_count == 1
    snapshot = await engine.set_auto_answer("TEST-1", "ask")
    assert snapshot["questionMode"] == "ask"
    question = await ask(engine, waiting, {"message": "Now answered by hand?"})
    await engine.answer_question("TEST-1", question["uid"], "By hand")
    assert engine.snapshot("TEST-1")["questions"][-1]["answer"] == "By hand"


async def test_a_question_it_cannot_answer_is_skipped_not_fatal(engine, waiting):
    first = await ask(engine, waiting, {"message": "Answerable?"})
    # The pane that would carry the answer is gone.
    with engine.db.session() as session:
        session.query(AgentSession).update({AgentSession.zellij_pane_id: "terminal_gone"})
    engine.zellij.write_line.reset_mock()

    answered = await engine.auto_answer_pending("TEST-1")

    assert answered == []
    with engine.db.session() as session:
        rows = {row.uid: row.answered for row in session.query(AgentQuestion).all()}
    assert rows == {first["uid"]: False}
    engine.zellij.write_line.assert_not_awaited()


# ------------------------------------------------------------------------------ the endpoint

def _login(client):
    """The loopback browser login every API test starts from."""
    assert client.post("/api/auth/local", headers={"Origin": "http://127.0.0.1"}).status_code == 200


def _post(client, path, body):
    """A human write: logged in, from the local browser (Origin == Host)."""
    return client.post(path, json=body, headers={"Origin": "http://127.0.0.1"})


def test_the_mode_endpoint_answers_pending_questions(engine, client, waiting):
    _login(client)
    _ask_open(engine, waiting, {"message": "Open when auto-answer goes on?"})
    response = _post(client, "/api/tasks/TEST-1/auto-answer", {"mode": "auto"})
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["questionMode"] == "auto"
    assert snapshot["questions"][0]["answer"] == "yes"
    engine.zellij.write_line.assert_awaited_once_with("agentflow-TEST-1", "terminal_7", "yes")

    response = _post(client, "/api/tasks/TEST-1/auto-answer", {"mode": "ask"})
    assert response.status_code == 200 and response.json()["questionMode"] == "ask"


def test_pause_parks_the_task_and_resume_lets_it_continue(engine, client, waiting):
    _login(client)
    _ask_open(engine, waiting, {"message": "Parked on this question?"})
    snapshot = engine.snapshot("TEST-1")
    assert snapshot["status"] == "ACTIVE"
    snapshot = _post(client, "/api/tasks/TEST-1/auto-answer", {"mode": "pause"}).json()
    assert snapshot["questionMode"] == "pause"
    assert snapshot["status"] == "NEEDS_HUMAN_REVIEW"
    engine.zellij.write_line.assert_not_awaited()

    snapshot = engine.snapshot("TEST-1")
    assert snapshot["status"] == "NEEDS_HUMAN_REVIEW"
    # The parked task still waits for its question: resume lets the agents run, the human
    # answers the question (or stops the task) as usual.
    response = client.post("/api/tasks/TEST-1/resume", headers={"Origin": "http://127.0.0.1"})
    assert response.status_code == 200
    assert response.json()["status"] == "NEEDS_HUMAN_REVIEW"
    _answer = engine.answer_question("TEST-1", snapshot["questions"][0]["uid"], "Handled by hand")
    _run(_answer)
    assert engine.snapshot("TEST-1")["status"] == "ACTIVE"


def test_stop_a_parked_task_cancels_it_like_any_other(engine, client, waiting):
    _login(client)
    _ask_open(engine, waiting, {"message": "Parked on this question?"})
    _post(client, "/api/tasks/TEST-1/auto-answer", {"mode": "pause"})
    assert client.post("/api/tasks/TEST-1/cancel", headers={"Origin": "http://127.0.0.1"}).status_code == 200


def test_the_mode_endpoint_refuses_unknown_values(engine, client):
    _login(client)
    for body in ({}, {"mode": "yes"}, {"mode": "AUTO"}, {"mode": "auto", "extra": 1}):
        assert _post(client, "/api/tasks/TEST-1/auto-answer", body).status_code == 422


def test_the_endpoint_needs_a_logged_in_human(client):
    assert client.post("/api/tasks/TEST-1/auto-answer", json={"mode": "auto"}).status_code == 401


def test_pause_parks_a_task_whose_question_already_waits(engine, waiting):
    """A question asked while the mode was "ask" parks the task as soon as the mode goes to
    "pause" - the human still decides over the question itself."""
    _ask_open(engine, waiting, {"message": "Waiting since before the pause?"})
    snapshot = engine.snapshot("TEST-1")
    assert snapshot["status"] == "ACTIVE"
    snapshot = _run(engine.set_auto_answer("TEST-1", "pause"))
    assert snapshot["questionMode"] == "pause"
    assert snapshot["status"] == "NEEDS_HUMAN_REVIEW"
    engine.zellij.write_line.assert_not_awaited()
    # Resuming while the question is still open keeps the task parked; answering it lets it run.
    snapshot = _run(engine.resume_from_pause("TEST-1"))
    assert snapshot["status"] == "NEEDS_HUMAN_REVIEW"
    snapshot = _run(engine.answer_question("TEST-1", snapshot["questions"][0]["uid"], "Handled by hand"))
    assert snapshot["status"] == "ACTIVE"


def _ask_open(engine, waiting, data):
    """Ask a question from the endpoint tests: the waiting fixture's run and pane are set up on
    this thread, so the question is raised on the test's own event loop."""
    return _run(ask(engine, waiting, data))


def _run(coro):
    """Run a coroutine on the test's own event loop (the fixtures' engine belongs to it)."""
    import asyncio

    return asyncio.run(coro)