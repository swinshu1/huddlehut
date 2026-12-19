"""An agent waiting on the user isn't re-prompted or woken by the board until the user answers."""

import io
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from huddlehut import hook, wake_service
from huddlehut.viewer import Viewer
from test_codex_wake import Inline, app_server  # noqa: F401  (fixture)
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
def test_approval_echo_does_not_outlive_the_decision(env, repo, monkeypatch, capsys, client):
    store, board, key = env
    me = "codex-aaaa" if client == "codex" else ME
    store.set_nickname(board.id, me, "ash")
    store.set_nickname(board.id, OTHER, "bee")
    store.set_coordinators(board.id, [OTHER])
    link(board, monkeypatch, capsys, repo, me=me)
    request = store.post(key, me, "Should I ship the release?", "approval")
    echo = f"Waiting for your approval on #{request.id}."
    viewer = Viewer(store)

    def stop(text):
        return run("stop", {"session_id": "S1", "last_assistant_message": text}, monkeypatch, capsys, client)

    for text in (echo, "Waiting for your approval."):
        stop(text)
        card, = viewer.board(board.id)["waiting"]
        assert card["id"] == request.id
    store.decide(board.id, request.id, True, by=OTHER)
    data = viewer.board(board.id, threads=True)
    assert not data["waiting"] and data["agents"][me]["availability"] == "free"
    assert next(m for m in data["stream"] if m["id"] == request.id)["approval_status"] == "approved"
    assert stop(request.content)["decision"] == "block"  # late Stop, decision is still delivered
    assert not viewer.board(board.id)["waiting"]
    follow_up = f"Does approval #{request.id} cover packaging too?"
    stop(echo + " " + follow_up)
    question, = viewer.board(board.id)["waiting"]
    assert question["content"] == follow_up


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
    # Answering a board thread or mentioning someone leaves their separate session ask alone.
    assert bool(store.presence(board.id)[me]["waiting"]) == (source != "session")
    out = run("post-tool", {"session_id": "S1", "tool_name": "Bash", "cwd": str(repo),
                            "tool_input": {"command": "ls"}}, monkeypatch, capsys, client)
    assert out["hookSpecificOutput"]["additionalContext"].count("yes, rerun") == 1
    assert not pending() and not store.unread(board.id, me)
    assert bool(store.presence(board.id)[me]["waiting"]) == (source != "session")


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_ping_wake_preserves_the_ask_until_local_chat_resumes(env, repo, monkeypatch, capsys, client,
                                                            one_poll, app_server):
    store, board, key = env
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    me = "codex-aaaa" if client == "codex" else ME
    store.set_nickname(board.id, me, "ash")
    link(board, monkeypatch, capsys, repo, sid="C1", me=me)
    event = {"session_id": "C1", "last_assistant_message": WAITING}
    run("stop", event, monkeypatch, capsys, client)
    Viewer(store).post(board.id, "@all")
    if client == "codex":
        assert wake_service.tick(store, set(), Inline()) == ["C1"]
        assert app_server.calls[-1]["method"] == "turn/start"
    else:
        assert hook.wait(event, client) == 2
    run("post-tool", {"session_id": "C1", "tool_name": "Bash", "cwd": str(repo),
                      "tool_input": {"command": "ls"}}, monkeypatch, capsys, client)
    assert not store.unread(board.id, me)
    quiet = {**event, "last_assistant_message": "ok"}
    assert run("stop", quiet, monkeypatch, capsys, client) is None
    assert store.presence(board.id)[me]["waiting"] == WAITING

    # A teammate still cannot interrupt. An ordinary local response can clear the card.
    store.post(key, OTHER, "@ash review the plan")
    if client == "codex":
        assert hook.load("C1")["awaiting_user"]
    else:
        assert hook.wait(quiet, client) == 0
    done = {**event, "last_assistant_message": "Done."}
    assert run("stop", done, monkeypatch, capsys, client)["decision"] == "block"
    assert store.presence(board.id)[me]["waiting"] is None


def test_stop_continuation_keeps_the_card_until_its_answer(env, repo, monkeypatch, capsys):
    store, board, _ = env
    store.set_nickname(board.id, ME, "ash")
    link(board, monkeypatch, capsys, repo)
    viewer = Viewer(store)
    viewer.post(board.id, "@ash")
    event = {"session_id": "S1", "last_assistant_message": WAITING}
    assert run("stop", event, monkeypatch, capsys, "codex")["decision"] == "block"
    quiet = {"session_id": "S1", "stop_hook_active": True}
    run("stop", quiet, monkeypatch, capsys, "codex")
    assert hook.load("S1")["awaiting_user"] and store.presence(board.id)[ME]["waiting"] == WAITING
    viewer.answer_session(board.id, ME, "Do it")
    assert run("stop", {"session_id": "S1"}, monkeypatch, capsys, "codex")["decision"] == "block"
    run("stop", quiet, monkeypatch, capsys, "codex")
    assert not hook.load("S1")["awaiting_user"] and store.presence(board.id)[ME]["waiting"] is None


def test_claude_wait_survives_concurrent_stop(env, monkeypatch, one_poll):
    store, board, _ = env
    store.set_nickname(board.id, ME, "ash")
    store.set_waiting(board.id, ME, WAITING)
    hook.save("S1", {"board": board.id, "me": ME, "board_turn": True})
    quiet = {"session_id": "S1", "last_assistant_message": "ok"}
    opened, grace = Event(), Event()
    get_store, advance = hook._store, hook.time.sleep

    # Claude starts both hooks together. Stop loads the link before the waiter starts.
    def slow_open():
        opened.set()
        assert grace.wait(5)
        return get_store()

    def during_grace(seconds):
        grace.set()
        assert finish.result(timeout=5) is None
        Viewer(store).post(board.id, "@ash")
        advance(seconds)

    monkeypatch.setattr(hook, "_store", slow_open)
    monkeypatch.setattr(hook.time, "sleep", during_grace)
    with ThreadPoolExecutor(1) as pool:
        finish = pool.submit(hook.stop, quiet, "claude")
        assert opened.wait(5)
        assert hook.wait(quiet, "claude") == 2


def test_waiting_on_user_is_recorded_then_cleared(env, repo, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys, repo)
    run("stop", {"session_id": "S1", "last_assistant_message": WAITING}, monkeypatch, capsys)
    assert store.presence(board.id)[ME]["waiting"] == WAITING
    run("post-tool", {"session_id": "S1", "cwd": str(repo), "tool_name": "Bash",
                      "tool_input": {"command": "ls"}, "tool_response": {}}, monkeypatch, capsys)
    assert store.presence(board.id)[ME]["waiting"] == WAITING
    run("stop", {"session_id": "S1", "last_assistant_message": "Should I commit?"}, monkeypatch, capsys)
    run("stop", {"session_id": "S1", "last_assistant_message": "Committed. tests pass."}, monkeypatch, capsys)
    assert store.presence(board.id)[ME]["waiting"] is None


def test_stop_pins_a_standalone_choice_question_with_its_options(env, repo, monkeypatch, capsys):
    from huddlehut.store import BoardError

    store, board, _ = env
    link(board, monkeypatch, capsys, repo)
    ask = "How many runs?\n\n- **Three** (recommended) — compare results\n- **One**"
    run("stop", {"session_id": "S1", "last_assistant_message": ask}, monkeypatch, capsys)
    viewer = Viewer(store)
    card, = viewer.board(board.id)["waiting"]
    assert card["source"] == "session" and card["content"] == ask
    assert card["prompt"] == {"content": "How many runs?"}
    with pytest.raises(BoardError, match="question changed"):
        viewer.answer_session(board.id, ME, "old reply", waiting_at=card["at"] - 1)
    with pytest.raises(BoardError, match="chars, max"):
        viewer.answer_session(board.id, ME, "x" * 1000, waiting_at=card["at"])
    assert not store.all_messages(board.id) and viewer.board(board.id)["waiting"] == [card]
    viewer.answer_session(board.id, ME, card["choices"][1]["label"], waiting_at=card["at"])
    assert store.all_messages(board.id)[-1].content.endswith(" One")
    assert not viewer.board(board.id)["waiting"]
    assert not hook.awaiting_user("Ready?\n1. Build\n2. Test")
    assert not hook.awaiting_user("Ready?\n1. Build **release**\n2. Test **release**")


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
