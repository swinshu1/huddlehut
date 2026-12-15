"""An agent waiting on the user isn't re-prompted or woken by the board until the user answers."""

import io
import time
from types import SimpleNamespace

import pytest

from huddlehut import hook, wake_service
from huddlehut.viewer import Viewer
from test_coordination import ME, OTHER, env, link, repo, run  # noqa: F401  (fixtures)

WAITING = "Still waiting on you. End the `/goal`, or say “rerun” when you want the measurement."


def test_stop_lets_an_agent_waiting_on_the_user_stop(env, repo, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys, repo)
    store.post(key, OTHER, "@aaaa can you rerun the milestone check?", "question")
    assert run("stop", {"session_id": "S1", "last_assistant_message": WAITING}, monkeypatch, capsys) is None
    assert len(store.unread(board.id, ME)) == 1                 # kept for its next turn, not consumed
    out = run("stop", {"session_id": "S1", "last_assistant_message": "Done. tests pass."}, monkeypatch, capsys)
    assert out == {"decision": "block", "reason": hook.WAKE_NOTICE}
    assert len(store.unread(board.id, ME)) == 1


@pytest.fixture
def one_poll(monkeypatch):
    """Let the real waiter poll once regardless of local database startup time."""
    now = time.time()

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(hook, "time", SimpleNamespace(time=lambda: now, sleep=advance))
    monkeypatch.setattr(hook, "WAIT_SECONDS", hook.WAIT_GRACE + hook.WAIT_POLL)


def test_waiter_does_not_wake_an_agent_waiting_on_the_user(env, repo, monkeypatch, capsys, one_poll):
    store, board, key = env
    link(board, monkeypatch, capsys, repo)
    store.post(key, OTHER, "@aaaa ping", "note")
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"session_id": "S1", "last_assistant_message": "Should I commit these?"}'))
    assert hook.main(["wait", "--client", "claude"]) == 0
    assert len(store.unread(board.id, ME)) == 1


@pytest.mark.parametrize("client", ["codex", "claude"])
@pytest.mark.parametrize("source", ["session", "question", "mention"])
def test_viewer_answer_reaches_a_waiting_session_once(env, repo, monkeypatch, capsys, client, source, one_poll):
    store, board, key = env
    me = "codex-aaaa" if client == "codex" else ME
    store.set_nickname(board.id, me, "ash")
    store.set_nickname(board.id, "codex-cccc", "bee")
    link(board, monkeypatch, capsys, repo, me=me)
    question = store.post(key, me, "@user should I rerun?", "question")
    event = {"session_id": "S1", "last_assistant_message": "Should I rerun?"}
    run("stop", event, monkeypatch, capsys, client)
    viewer = Viewer(store)
    store.post(key, OTHER, "@ash check back later")
    viewer.post(board.id, "@bee check the package")
    viewer.post(board.id, "general news")

    def pending():
        if client == "codex":
            return bool(wake_service.due(store, [("S1", hook.load("S1"))]))
        return hook.wait(event, "claude") == 2

    assert not pending()
    if source == "session":
        answer = viewer.answer_session(board.id, me, "yes, rerun")
    elif source == "question":
        answer = viewer.post(board.id, "yes, rerun", reply_to=question.id)
    else:
        answer = viewer.post(board.id, "@ash yes, rerun")
    assert pending()
    assert store.unread(board.id, me)[-1].id == answer["id"]
    assert not store.presence(board.id)[me]["waiting"]
    out = run("post-tool", {"session_id": "S1", "tool_name": "Bash", "cwd": str(repo),
                            "tool_input": {"command": "ls"}}, monkeypatch, capsys, client)
    assert out["hookSpecificOutput"]["additionalContext"].count("yes, rerun") == 1
    assert not pending() and not store.unread(board.id, me)


def test_waiting_on_user_is_recorded_then_cleared(env, repo, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys, repo)
    run("stop", {"session_id": "S1", "last_assistant_message": WAITING}, monkeypatch, capsys)
    assert store.presence(board.id)[ME]["waiting"] == WAITING
    run("post-tool", {"session_id": "S1", "cwd": str(repo), "tool_name": "Bash",          # user answered,
                      "tool_input": {"command": "ls"}, "tool_response": {}}, monkeypatch, capsys)  # it's working
    assert store.presence(board.id)[ME]["waiting"] is None
    run("stop", {"session_id": "S1", "last_assistant_message": "Should I commit?"}, monkeypatch, capsys)
    run("stop", {"session_id": "S1", "last_assistant_message": "Committed. tests pass."}, monkeypatch, capsys)
    assert store.presence(board.id)[ME]["waiting"] is None


def test_pin_keeps_the_ask_not_a_mid_word_tail():
    from huddlehut.store import ask_tail
    reply = "Ran the hard tier. " * 40 + "\n\nStill waiting on you. Say rerun when you want the measurement."
    assert ask_tail(reply) == "Still waiting on you. Say rerun when you want the measurement."
    long_para = "Context sentence number one goes here. " * 30 + "Should I launch hard12v2?"
    t = ask_tail(long_para)
    assert len(t) <= 500 and t.endswith("Should I launch hard12v2?") and t[0].isupper()


def test_pin_keeps_only_the_asking_sentences():
    from huddlehut.store import ask_tail
    reply = ("Results are in: 3/12 attacker wins. The environment has credentials that work.\n\n"
             "I posted the fix on the board for the other session. Should I launch hard12v2 now? "
             "It takes about 40 minutes.")
    assert ask_tail(reply) == "Should I launch hard12v2 now?"


def test_reports_that_mention_the_user_are_not_asks():
    from huddlehut.hook import awaiting_user
    assert not awaiting_user("The other session has already started the rerun with your go-ahead, so there's nothing left to tell it.")
    assert awaiting_user("Ready to merge. I need your go-ahead.")
    assert awaiting_user("Two options above. Your call.")
