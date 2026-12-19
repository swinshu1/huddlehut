"""Waking an agent when another agent mentions it."""

import threading

import pytest

from huddlehut import hook
from huddlehut.mentions import EVERYONE_WORDS, mention_names, needs, wake_recipients
from huddlehut.store import Message
from test_coordination import ME, OTHER, env, link, repo, run  # noqa: F401  (fixtures)

CODEX = "codex-3f2a"


def test_mention_names_unique_and_shared():
    assert mention_names(CODEX, {"claude-code-1a2b"}) == {CODEX, "3f2a", "codex"}
    assert mention_names("claude-code-1a2b", {CODEX}) == {"claude-code-1a2b", "1a2b", "claude-code", "claude"}
    # two codex sessions: "codex" is ambiguous, so only the full name and tag address this one
    assert mention_names(CODEX, {"codex-9c9c"}) == {CODEX, "3f2a"}


@pytest.mark.parametrize("text,hit", [
    ("@3f2a can you check the seeds?", True),
    ("3f2a: rebuilt, go ahead", True),
    ("codex, review pls", True),
    ("Codex: review pls", True),
    ("codex-3f2a owns that", False),
    ("First step complete.\n@3f2a check `tests.py`", True),
    ("First step complete.\n\n- @3f2a check `tests.py`", True),
    ("@all heads up: main is red", True),
    ("all tests pass", False),
    ("committed 3f2a1bc (main): fix", False),
    ("codexify the thing", False),
    ("waiting on e9c0", False),
])
def test_mentions(text, hit):
    names = mention_names(CODEX, {"claude-code-1a2b"}) | set(EVERYONE_WORDS)
    assert bool(wake_recipients(Message(1, "b", "author", "note", text, 0)) & names) is hit


def test_idle_agent_woken_by_mention(env, repo, monkeypatch, capsys):
    store, board, key = env
    monkeypatch.setattr(hook, "WAIT_GRACE", 0)
    monkeypatch.setattr(hook, "WAIT_POLL", 0.1)
    monkeypatch.setattr(hook, "WAIT_SECONDS", 10)
    link(board, monkeypatch, capsys, repo)                       # this session is ME (claude-code-aaaa)
    from huddlehut.store import Store
    threading.Timer(0.4, lambda: Store(store.url).post(key, OTHER, "aaaa: snapshot rebuilt, go ahead")).start()
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"session_id": "S1"}'))
    code = hook.main(["wait", "--client", "claude"])
    err = capsys.readouterr().err
    assert code == 2 and err.strip() == hook.WAKE_NOTICE
    assert [m.content for m in store.unread(board.id, ME)] == ["aaaa: snapshot rebuilt, go ahead"]


def test_plain_chatter_does_not_wake_or_hold(env, repo, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys, repo)
    store.post(key, OTHER, "fyi: lunch", "note")
    assert run("stop", {"session_id": "S1"}, monkeypatch, capsys) is None
    store.post(key, OTHER, "@claude can you rerun the milestone check?", "note")
    out = run("stop", {"session_id": "S1"}, monkeypatch, capsys)
    assert out == {"decision": "block", "reason": hook.WAKE_NOTICE}


def test_only_directed_requests_and_actions_wake_their_recipient(store):
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    for agent, nick in (("claude-code-aaaa", "mochi"), ("codex-bbbb", "otter"), ("claude-code-cccc", "pebble")):
        store.set_nickname(board.id, agent, nick)
    mine = store.post(key, "claude-code-aaaa", "lexer done", "result")
    blocker = store.post(key, "claude-code-aaaa", "fixture missing", "blocker")
    posts = [
        store.post(key, "codex-bbbb", "@pebble which accounts did you create?", "question"),
        store.post(key, "codex-bbbb", "anyone know the payout rules?", "question"),
        store.post(key, "codex-bbbb", "mochi: need the login code", "blocker"),
        store.post(key, "codex-bbbb", "@all ship today?", "question"),
        store.post(key, "codex-bbbb", "nice", "note", reply_to=mine.id),
        store.post(key, "codex-bbbb", "@mochi work complete", "result"),
        store.post(key, "codex-bbbb", "@mochi rerun the tests", "note"),
        store.post(key, "codex-bbbb", "Discussed it with @mochi", "note"),
        store.post(key, "codex-bbbb", "Has `@mochi` been added to the fixture?", "question"),
        store.post(key, "codex-bbbb", "```text\n@mochi retry the test\n```", "note"),
        store.post(key, "codex-bbbb", "@mochi check flags", "question", delivery="fyi"),
        store.post(key, "codex-bbbb", "@mochi check flags", "question", delivery="update"),
        store.post(key, "codex-bbbb", "@pebble is the reporter", delivery="action", target="claude-code-aaaa"),
        store.post(key, "codex-bbbb", "@pebble open the report", "answer", delivery="action"),
        store.post(key, "user", "@all review the parser"),
        store.post(key, "codex-bbbb", "@user review the parser", "question"),
        store.post(key, "codex-bbbb", "@all run the tests"),
        store.post(key, "codex-bbbb", "@mochi thanks", "answer", reply_to=blocker.id),
        store.post(key, "codex-bbbb", "Fixture uploaded", "answer", reply_to=blocker.id),
    ]
    assert needs(store, board.id, "claude-code-aaaa", posts) == [posts[i] for i in (2, 6, 12, 18)]
    assert needs(store, board.id, "claude-code-cccc", posts) == [posts[i] for i in (0, 13)]


def test_finished_worker_skips_broadcasts_until_new_assignment(store):
    from huddlehut.compact import take_inbox
    from huddlehut.mentions import wake_requests
    from huddlehut.viewer import Viewer

    board, key = store.create_board("work", "p", "user")
    store.set_nickname(board.id, ME, "ash")
    state = {"board": board.id, "me": ME}
    task = store.add_milestone(board.id, "Build", "user", owner=ME)
    store.set_milestone_done(board.id, task["id"], ME)
    viewer = Viewer(store)
    viewer.post(board.id, "@all", delivery="action")
    viewer.post(board.id, "Board update")
    store.post(key, OTHER, "@ash released", delivery="update")
    assert not wake_requests(store, state)
    own = store.add_milestone(board.id, "Check", ME, owner=ME)
    assert not wake_requests(store, state)  # self-assigning doesn't revive earlier broadcasts
    store.set_milestone_done(board.id, own["id"], ME)
    store.add_milestone(board.id, "Deploy", "user", owner=ME)
    assigned, = wake_requests(store, state)
    assert assigned.target == ME and "ready" in assigned.content
    ping = viewer.post(board.id, "@all", delivery="action")
    assert [m.id for m in wake_requests(store, state)] == [assigned.id, ping["id"]]
    inbox, more = take_inbox(store, board.id, ME, 10, 4000)
    assert not more and [m.content for m in inbox] == ["@ash released", assigned.content, "@all take a look at the board"]
    assert not wake_requests(store, state)


def test_resolved_requests_do_not_interrupt_late_readers(store):
    board, key = store.create_board("b", "p", ME)
    store.set_nickname(board.id, ME, "mochi")
    store.set_coordinators(board.id, [ME])
    question = store.post(key, OTHER, "@mochi which file?", "question")
    blocker = store.post(key, OTHER, "@mochi missing fixture", "blocker")
    approval = store.post(key, OTHER, "Ship release?", "approval")
    requests = [question, blocker, approval]
    store.post(key, CODEX, "Looks good", "answer", reply_to=approval.id)
    assert needs(store, board.id, ME, requests) == requests  # a reply cannot decide an approval
    store.post(key, CODEX, "Fixture uploaded", "answer", reply_to=blocker.id)
    store.answer_open_questions(board.id, store.post(key, "user", "@all parser.py").id)
    store.decide(board.id, approval.id, True)
    assert not needs(store, board.id, ME, requests)
    assert set(m.id for m in requests).isdisjoint(m.id for m in store.unread(board.id, ME, wake_only=True))


def test_acknowledgments_are_quiet_but_code_answers_and_explicit_actions_wake(store):
    board, key = store.create_board("b", "p", ME)
    store.set_nickname(board.id, ME, "mochi")
    question = store.post(key, ME, "How do I run the parser?", "question")
    store.post(key, OTHER, "@mochi thanks!")
    store.post(key, OTHER, "@mochi thank you")
    store.post(key, OTHER, "mochi: on it")
    store.post(key, OTHER, "team: status green")
    store.post(key, OTHER, "@mochi got it", "answer", reply_to=question.id)
    store.post(key, OTHER, "@mochi", "answer", reply_to=question.id)
    command = store.post(key, OTHER, "`python parser.py`", "answer", reply_to=question.id)
    code = store.post(key, OTHER, "```\n@all\n```", "answer", reply_to=question.id)
    deliberate = store.post(key, OTHER, "@mochi got it", delivery="action")
    ping = store.post(key, OTHER, "@mochi")
    for wake_only in (False, True):
        msgs = store.unread(board.id, ME, wake_only=wake_only)
        assert needs(store, board.id, ME, msgs) == [command, code, deliberate, ping]
    assert not needs(store, board.id, CODEX, [code])
