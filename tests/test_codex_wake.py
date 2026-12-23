"""The wake service signals idle Codex threads for explicit board pings."""

import json
import os
import re
import threading
import time
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from websockets.exceptions import ConnectionClosedError

from huddlehut import cli, codex_wake, hook, install, pairing, wake_service
from huddlehut.viewer import Viewer
from test_hooks import bash, env, link, run  # noqa: F401  (env is a fixture)


class Inline(Executor):
    """Runs submitted work right away, so a test sees a tick's wakes finish."""

    def submit(self, fn, *args, **kwargs):
        f = Future()
        f.set_result(fn(*args, **kwargs))
        return f


def transcript(path, *events):
    path.write_text("".join(json.dumps({"type": "event_msg", "payload": {"type": e}}) + "\n" for e in events))
    return str(path)


def codex_link(board, me, monkeypatch, capsys, sid="C1", key="", transcript_path=None):
    inp = {"session_id": sid, "tool_name": "mcp__huddlehut__join_board", "tool_input": {"key": key},
           "tool_response": [{"type": "text", "text": f"[{board.id} you={me}]\nb [repo]"}]}
    if transcript_path:
        inp["transcript_path"] = transcript_path
    return run("post-tool", inp, monkeypatch, capsys, client="codex")


@pytest.fixture
def app_server(tmp_path, monkeypatch):
    """Capture requests to a fixture daemon without starting Codex or opening a socket."""
    daemon = SimpleNamespace(mode="idle", calls=[], connections=[], before_reply={})
    socket = str(tmp_path / "codex.sock")
    monkeypatch.setattr(install, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr("huddlehut.store.CONFIG_FILE", install.CONFIG_FILE)

    class Connection:
        def __init__(self):
            self.responses = []

        def send(self, data):
            request = json.loads(data)
            daemon.calls.append(request)
            method = request["method"]
            if method in daemon.before_reply:
                daemon.before_reply[method]()
            if method == "initialized" or (method == "thread/resume" and daemon.mode == "eof"):
                return
            reply = {"jsonrpc": "2.0", "id": request["id"]}
            if method == "initialize":
                reply["result"] = {"userAgent": "codex-fixture"}
            elif method == "thread/resume" and daemon.mode in ("owned", "queued", "rejected"):
                message = "invalid thread" if daemon.mode == "rejected" else "thread C1 already has an active writer"
                reply["error"] = {"code": -32600, "message": message}
            elif method == "thread/queue/list":
                reply["result"] = {"data": [{"id": "pending"}] if daemon.mode == "queued" else []}
            elif method == "thread/queue/add":
                reply["result"] = {"queuedSubmission": {"id": "submission-1"}}
            elif method == "thread/resume":
                status = "active" if daemon.mode == "active" else "idle"
                reply["result"] = {"thread": {"id": "C1", "status": {"type": status}}}
            else:
                assert method == "turn/start"
                if daemon.mode == "malformed":
                    self.responses.append("{invalid")
                    return
                if daemon.mode == "rpc_error":
                    reply["error"] = {"code": -32000, "message": "test turn unavailable"}
                else:
                    reply["result"] = {"turn": {"id": "turn-1", "status": "inProgress"}}
            self.responses.append(json.dumps(reply))

        def recv(self, timeout=None):
            if not self.responses:
                raise ConnectionClosedError(None, None)
            return self.responses.pop(0)

    @contextmanager
    def connect(path, **kwargs):
        daemon.connections.append(path)
        assert path == socket
        yield Connection()

    monkeypatch.setattr(codex_wake, "codex_bin", lambda: str(tmp_path / "unused-codex"))
    monkeypatch.setattr(codex_wake, "daemon_socket", lambda _: socket)
    monkeypatch.setattr("websockets.sync.client.unix_connect", connect)
    monkeypatch.setenv("HUDDLEHUT_CODEX_WAKE", "1")
    return daemon


def test_codex_stop_marks_the_thread_idle_and_keeps_the_service_up(env, monkeypatch, capsys, tmp_path):
    store, board, key = env
    ensured = []
    monkeypatch.setattr(wake_service, "ensure", lambda: ensured.append(1) or True)
    t = transcript(tmp_path / "t.jsonl", "task_started", "task_complete")
    codex_link(board, "codex-cccc", monkeypatch, capsys, transcript_path=t)
    assert hook.load("C1")["client"] == "codex" and hook.load("C1")["transcript"] == t   # recorded on use

    run("stop", {"session_id": "C1", "cwd": "/work"}, monkeypatch, capsys, client="codex")
    state = hook.load("C1")
    assert state["stopped_at"] >= state["active"] and state["awaiting_user"] is False and state["cwd"] == "/work"
    assert ensured == [1]

    store.post(key, "claude-code-aaaa", "@cccc who owns ast.py?", "question")
    assert run("stop", {"session_id": "C1"}, monkeypatch, capsys, client="codex")[1]["decision"] == "block"
    assert ensured == [1]                                                    # kept going: not idle
    run("stop", {"session_id": "C1", "last_assistant_message": "Ship it?"}, monkeypatch, capsys, client="codex")
    assert hook.load("C1")["awaiting_user"] is True                          # the service leaves it be
    link(board, monkeypatch, capsys, sid="S1")
    run("stop", {"session_id": "S1"}, monkeypatch, capsys, client="claude")  # Claude Code wakes itself
    assert len(ensured) == 2


def test_unread_stop_notice_gets_one_idle_wake(env, app_server, monkeypatch, capsys):
    store, board, key = env
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    me, event = "codex-cccc", {"session_id": "C1"}
    codex_link(board, me, monkeypatch, capsys)
    ping = store.post(key, "user", "@cccc check the updated requirements")
    assert run("stop", event, monkeypatch, capsys, client="codex")[1]["decision"] == "block"
    # Codex can end the continuation without making a tool call.
    assert run("stop", {**event, "stop_hook_active": True}, monkeypatch, capsys, client="codex")[1] is None
    assert wake_service.tick(store, set(), Inline()) == ["C1"]
    hook.save("C1", {**hook.load("C1"), "waking_until": 0})
    assert wake_service.tick(store, set(), Inline()) == []
    assert sum(call["method"] == "turn/start" for call in app_server.calls) == 1
    resumed = run("session-start", {**event, "source": "resume"}, monkeypatch, capsys, client="codex")[1]
    assert resumed["hookSpecificOutput"]["additionalContext"] == hook.WAKE_NOTICE
    assert store.unread(board.id, me) == [ping]


def test_one_service_per_machine(env, monkeypatch):
    started = []
    monkeypatch.setenv("HUDDLEHUT_CODEX_WAKE", "1")
    monkeypatch.setattr(wake_service.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    held = wake_service._lock()                                              # a service is running
    assert wake_service.running() and not wake_service.ensure() and started == []
    held.close()
    assert not wake_service.running() and wake_service.ensure()
    cmd, kw = started[0]
    assert cmd[1:] == ["-m", "huddlehut.wake_service"] and kw["start_new_session"]
    monkeypatch.setenv("HUDDLEHUT_CODEX_WAKE", "0")
    assert not wake_service.ensure() and len(started) == 1


def test_due_picks_idle_codex_threads_whose_agent_is_needed(env, tmp_path, monkeypatch):
    store, board, key = env
    done = transcript(tmp_path / "done", "task_started", "task_complete")
    busy = transcript(tmp_path / "busy", "task_complete", "task_started")
    now = time.time()
    links = {
        "idle": {"client": "codex", "me": "codex-0001", "transcript": done},
        "mid-turn": {"client": "codex", "me": "codex-0002", "transcript": busy},
        "asks-user": {"client": "codex", "me": "codex-0003", "transcript": done, "awaiting_user": True},
        "subagent": {"client": "codex", "me": "codex-0004", "transcript": done, "parent": "idle"},
        "claude": {"client": "claude", "me": "claude-code-0005"},
        "stopped": {"client": "codex", "me": "codex-0006", "active": now - 9, "stopped_at": now - 5},
        "unknown": {"client": "codex", "me": "codex-0007", "active": now - 9},   # never seen stopping
        "left": {"client": "codex", "me": "codex-0008", "transcript": done},
        "older": {"me": "codex-0009", "transcript": done},                       # linked before client was kept
    }
    for k, state in links.items():
        hook.save(k, {"board": board.id, **state})
        store.touch(board.id, state["me"])
    store.mark_left(board.id, "codex-0008")
    threads = wake_service.codex_threads()
    assert {k for k, _ in threads} == set(links) - {"subagent", "claude"}
    # A quiet tick has the links from the service's linger check. Load their shared board once.
    monkeypatch.setattr(wake_service, "codex_threads", Mock(wraps=wake_service.codex_threads))
    monkeypatch.setattr(store, "get_board", Mock(wraps=store.get_board))
    monkeypatch.setattr(store, "presence", Mock(wraps=store.presence))
    assert wake_service.tick(store, set(), Inline(), threads) == []
    wake_service.codex_threads.assert_not_called()
    store.get_board.assert_called_once_with(board.id)
    store.presence.assert_called_once_with(board.id)

    store.post(key, "user", "@all rebase on main", delivery="action")
    assert not wake_service.due(store, threads)
    recipients = " ".join("@" + state["me"] for state in links.values())
    store.post(key, "claude-code-aaaa", f"{recipients} rebase on main")
    assert sorted(k for k, _, _ in wake_service.due(store, wake_service.codex_threads())) == ["idle", "older", "stopped"]
    store.mark_left(board.id, "codex-0006")
    assert sorted(k for k, _, _ in wake_service.due(store, threads)) == ["idle", "older"]
    store.touch(board.id, "codex-0006")
    assert [k for k, _, _ in wake_service.due(store, wake_service.codex_threads(), busy={"idle", "older"})] == ["stopped"]


def test_a_link_without_a_transcript_is_found_by_thread_id(env, monkeypatch, tmp_path):
    """Links made before hooks recorded transcripts still get woken: Codex keeps each thread's transcript
    at a path named by its thread id, which is the link's key."""
    store, board, key = env
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(wake_service, "POLL", 0)
    day = tmp_path / "codex" / "sessions" / "2026" / "11" / "17"
    day.mkdir(parents=True)
    tid = "01a1ec8c-8882-73e1-a200-44bb202e5f7e"
    hook.save(tid, {"board": board.id, "me": "codex-af18"})                # an old link: no client, transcript
    store.touch(board.id, "codex-af18")
    store.post(key, "user", "@af18 come back", "note")
    assert wake_service.due(store, wake_service.codex_threads()) == []      # can't tell if it's idle yet
    path = day / f"rollout-2026-11-17T18-46-35-{tid}.jsonl"
    transcript(path, "task_started", "task_complete")
    assert wake_service.transcript_of(tid, hook.load(tid)) == str(path)
    hook.save(tid, {**hook.load(tid), "active": 1, "stopped_at": 2})
    hook.session_end({"session_id": tid}, "codex")  # no path in the event or the legacy link
    assert [k for k, _, _ in wake_service.due(store, wake_service.codex_threads())] == [tid]
    transcript(path, "task_complete", "task_started")
    later = time.time() + 1  # deterministically newer than Stop and unload, even on a coarse filesystem
    os.utime(path, (later, later))
    assert wake_service.due(store, wake_service.codex_threads()) == []      # mid-turn: leave it be


def test_poll_skips_passive_posts_and_retired_assignments_without_consuming_updates(env, monkeypatch):
    store, board, key = env
    me, other = "codex-cccc", "claude-code-aaaa"
    store.set_nickname(board.id, me, "mochi")
    store.set_nickname(board.id, other, "fig")
    mid = store.add_milestone(board.id, "check build", "user", owner=me)["id"]
    store.configure_milestone(board.id, mid, "user", owner=other)
    updates = [
        store.post(key, other, "@mochi parser ready", "result"),
        store.post(key, other, "@mochi still working", "status"),
        store.post(key, other, "@mochi see notes", "note", delivery="update"),
        store.post(key, other, "lunch break"),
    ]
    store.post(key, other, "@mochi see docs", delivery="fyi")
    links = [("thread", {"board": board.id, "me": me, "active": 1, "stopped_at": 2})]
    scanned = []
    needs = wake_service.mentions.needs

    def capture(store, board_id, me, msgs, **kwargs):
        scanned.extend(msgs)
        return needs(store, board_id, me, msgs, **kwargs)

    monkeypatch.setattr(wake_service.mentions, "needs", capture)
    assert not wake_service.due(store, links) and not scanned
    ping = store.post(key, other, "mochi: check the parser", "question")
    action = store.post(key, other, "Check output", delivery="action", target=me)
    assert wake_service.due(store, links)[0][2] == scanned == [ping, action]
    assert store.unread(board.id, me, active_only=True) == updates + scanned


def test_a_tick_signals_explicit_pings_without_sending_or_consuming_posts(env, monkeypatch, capsys, tmp_path, app_server):
    store, board, key = env
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    t = transcript(tmp_path / "t.jsonl", "task_started", "task_complete")
    codex_link(board, "codex-cccc", monkeypatch, capsys, key=key, transcript_path=t)
    store.set_nickname(board.id, "codex-cccc", "acorn")
    run("stop", {"session_id": "C1", "cwd": str(tmp_path)}, monkeypatch, capsys, client="codex")

    mine = store.post(key, "codex-cccc", "Ready for review", "note")
    posts = [
        store.post(key, "claude-code-aaaa", "Review complete", "answer", reply_to=mine.id),
        store.post(key, "claude-code-aaaa", "Who owns the tests?", "question"),
        store.post(key, "claude-code-aaaa", "Fixtures are missing", "blocker"),
        store.post(key, "claude-code-aaaa", "@acorn finished the lexer", "status"),
        store.post(key, "claude-code-aaaa", "See example `@acorn`", "question"),
        store.post(key, "user", "@everyone verify seed checks", "note"),
    ]
    busy = set()
    assert wake_service.tick(store, busy, Inline()) == [] and not app_server.connections
    posts.extend([
        store.post(key, "claude-code-aaaa", "acorn: are the seeds rebuilt?", "question"),
        store.post(key, "claude-code-aaaa", "Updated fixtures", "status"),
    ])
    assert wake_service.tick(store, busy, Inline()) == ["C1"] and busy == set()

    calls = app_server.calls.copy()
    assert [call["method"] for call in calls] == ["initialize", "initialized", "thread/resume", "turn/start"]
    assert calls[2]["params"] == {"threadId": "C1", "excludeTurns": True}
    assert calls[3]["params"] == {"threadId": "C1", "input": [],
                                   "toolOutput": {"name": "huddlehut", "output": hook.WAKE_NOTICE}}
    raw = json.dumps(calls)
    assert key not in raw and all(post.content not in raw for post in [mine, *posts])
    assert "read_messages()" in hook.WAKE_NOTICE and '"ok"' not in hook.WAKE_NOTICE
    assert [post.id for post in store.unread(board.id, "codex-cccc")] == [post.id for post in posts]
    state = hook.load("C1")
    assert state["waking_until"] > time.time()
    assert wake_service.tick(store, busy, Inline()) == []

    hook.save("C1", {**state, "waking_until": 0})
    assert wake_service.tick(store, busy, Inline()) == [] and app_server.calls == calls
    _, out, _ = run("post-tool", bash("C1"), monkeypatch, capsys, client="codex")
    context = out["hookSpecificOutput"]["additionalContext"]
    assert [post.content for post in posts if post.content in context] == [
        "@acorn finished the lexer", "acorn: are the seeds rebuilt?",
    ]
    assert store.unread(board.id, "codex-cccc") == []

    ping = store.post(key, "claude-code-aaaa", "Review ready", delivery="action", target="codex-cccc")
    assert wake_service.tick(store, busy, Inline()) == ["C1"]
    assert [post.id for post in store.unread(board.id, "codex-cccc")] == [ping.id]
    assert sum(call["method"] == "turn/start" for call in app_server.calls) == 2


@pytest.mark.parametrize("mode,archive_first", [("idle", False), ("owned", False), ("idle", True)])
def test_reping_after_idle_unload_and_fast_stop(env, app_server, tmp_path, monkeypatch, capsys, mode, archive_first):
    store, board, _ = env
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    monkeypatch.setattr(wake_service, "POLL", 0)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    app_server.mode = mode
    install.set_setting("codex_fallback", "queue")
    client, me = "codex:C1", "codex-cccc"
    store.identity(client, me)
    grant = pairing.redeem(store, pairing.invite(store, board.id), client, me, "acorn")
    store.set_nickname(board.id, me, "acorn")
    path = tmp_path / "sessions" / "rollout-test-C1.jsonl"
    path.parent.mkdir()
    codex_link(board, me, monkeypatch, capsys, transcript_path=transcript(path, "task_started", "task_complete"))
    event = {"session_id": "C1", "reason": "other"}
    run("stop", event, monkeypatch, capsys, "codex")
    run("session-end", event, monkeypatch, capsys, "codex")
    assert pairing.current(store, client, me) == grant
    viewer = Viewer(store)
    for _ in range(2):
        ping = viewer.post(board.id, "@acorn", delivery="action")
        assert wake_service.tick(store, set(), Inline()) == ["C1"]
        assert hook.load("C1")["woken"] == ping["id"]
        assert wake_service.tick(store, set(), Inline()) == []
        run("post-tool", bash("C1"), monkeypatch, capsys, "codex")
        assert not store.unread(board.id, me)
        run("stop", event, monkeypatch, capsys, "codex")
    signals = [c["method"] for c in app_server.calls if c["method"] in ("turn/start", "thread/queue/add")]
    assert signals == ["turn/start" if mode == "idle" else "thread/queue/add"] * 2

    # The archive move can race SessionEnd during a wake. A guard must not merely delay an archived wake.
    if archive_first:
        hook.save("C1", {**hook.load("C1"), "waking_until": time.time() + 60})
        path.rename(tmp_path / "archived.jsonl")
    run("session-end", event, monkeypatch, capsys, "codex")
    if not archive_first:
        path.rename(tmp_path / "archived.jsonl")
    elif state := hook.load("C1"):
        hook.save("C1", {**state, "waking_until": 0})
    viewer.post(board.id, "@acorn")
    assert wake_service.tick(store, set(), Inline()) == []
    assert not hook.load("C1") and not pairing.current(store, client, me)
    assert store.presence(board.id)[me]["state"] == "left"


def test_visible_reminder_only_for_an_opted_in_thread_owned_elsewhere(env, app_server):
    store, board, key = env
    me = "codex-cccc"
    hook.save("C1", {"board": board.id, "client": "codex", "me": me, "active": 1, "stopped_at": 2})
    pings = [store.post(key, "user", f"@cccc private reply {i}") for i in range(2)]

    def tick(mode):
        app_server.mode = mode
        app_server.calls.clear()
        hook.save("C1", {**hook.load("C1"), "retry_after": 0, "waking_until": 0})
        wake_service.tick(store, set(), Inline())
        return [call["method"] for call in app_server.calls]

    resume = ["initialize", "initialized", "thread/resume"]
    assert tick("owned") == resume
    assert cli.main(["config", "--codex-fallback", "queue"]) == 0
    assert tick("rejected") == resume  # same error code, different failure
    assert tick("active") == resume
    assert tick("queued") == resume + ["thread/queue/list"]
    assert tick("owned") == resume + ["thread/queue/list", "thread/queue/add"]
    assert app_server.calls[0]["params"]["capabilities"]["experimentalApi"] is True
    queued = app_server.calls[-1]["params"]
    assert queued["threadId"] == "C1" and queued["clientUserMessageId"]
    assert queued["input"] == [{"type": "text", "text": "Huddle Hut · read_messages()", "text_elements": []}]
    assert tick("owned") == []
    assert store.unread(board.id, me) == pings
    assert cli.main(["config", "--codex-fallback", "off"]) == 0
    store.post(key, "user", "@cccc next request")
    assert tick("owned") == resume


@pytest.mark.parametrize("mode, step", [("idle", "thread/resume"), ("owned", "thread/queue/list")])
def test_no_reminder_if_owner_reads_during_resume(env, app_server, mode, step):
    store, board, key = env
    me = "codex-cccc"
    hook.save("C1", {"board": board.id, "client": "codex", "me": me, "active": 1, "stopped_at": 2})
    ping = store.post(key, "user", "@cccc check the calendar")
    if mode == "owned":
        install.set_setting("codex_fallback", "queue")
    app_server.mode = mode
    app_server.before_reply[step] = lambda: store.set_cursor(board.id, me, ping.id)
    assert wake_service.tick(store, set(), Inline()) == ["C1"]
    assert app_server.calls[-1]["method"] == step
    assert not store.unread(board.id, me)
    assert "woken" not in hook.load("C1")


@pytest.mark.parametrize("failure", ["active", "eof", "malformed", "rpc_error"])
def test_an_unavailable_or_busy_daemon_keeps_the_ping_available_for_retry(env, app_server, failure):
    store, board, key = env
    app_server.mode = failure
    me = "codex-cccc"
    hook.save("C1", {"board": board.id, "client": "codex", "me": me, "active": 1, "stopped_at": 2})
    ping = store.post(key, "claude-code-aaaa", "@cccc review the lexer")
    busy = set()

    assert wake_service.tick(store, busy, Inline()) == ["C1"]
    assert [post.id for post in store.unread(board.id, me)] == [ping.id]
    expected = ["initialize", "initialized", "thread/resume"]
    if failure in ("malformed", "rpc_error"):
        expected.append("turn/start")
    assert [call["method"] for call in app_server.calls] == expected

    app_server.mode = "idle"
    assert not hook.load("C1")["waking_until"]
    assert wake_service.tick(store, busy, Inline()) == []
    hook.save("C1", {**hook.load("C1"), "retry_after": 0})
    assert wake_service.tick(store, busy, Inline()) == ["C1"]
    assert [post.id for post in store.unread(board.id, me)] == [ping.id]
    assert app_server.calls[-1]["method"] == "turn/start"
    assert wake_service.tick(store, busy, Inline()) == []


def test_a_backlog_of_routine_posts_does_not_hide_a_new_ping(env):
    store, board, key = env
    me = "codex-cccc"
    state = {"board": board.id, "client": "codex", "me": me, "active": 1, "stopped_at": 2}
    for _ in range(500):
        store.post(key, "claude-code-aaaa", "Fixture update")
    ping = store.post(key, "claude-code-aaaa", "@cccc review the lexer")

    due = wake_service.due(store, [("C1", state)])
    assert [(sid, [post.id for post in posts]) for sid, _, posts in due] == [("C1", [ping.id])]


def test_service_runs_alone_and_leaves_when_nothing_is_linked(env, monkeypatch):
    monkeypatch.setattr(wake_service, "LINGER", 0.2)
    monkeypatch.setattr(wake_service, "POLL", 0.05)
    held = wake_service._lock()
    assert wake_service.serve() == 0                                         # another one runs: step aside
    held.close()
    done = threading.Event()
    threading.Thread(target=lambda: (wake_service.serve(), done.set()), daemon=True).start()
    assert done.wait(5)
    assert "stopped: no Codex threads to watch" in (hook.HOME / "wake.log").read_text()


@pytest.mark.parametrize("fast_stop", [False, True])
def test_session_end_of_a_woken_turn_keeps_the_agent_on_the_board(env, monkeypatch, capsys, tmp_path, fast_stop):
    store, board, key = env
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    link(board, monkeypatch, capsys, sid="C1", me="codex-cccc")
    store.set_nickname(board.id, "codex-cccc", "acorn")
    state = hook.load("C1")
    hook.save("C1", {**state, "waking_until": time.time() + 60})
    link(board, monkeypatch, capsys, sid="C1", me="codex-cccc")            # the woken turn rejoins first
    if fast_stop:
        run("stop", {"session_id": "C1"}, monkeypatch, capsys, client="codex")
    run("session-end", {"session_id": "C1"}, monkeypatch, capsys, client="codex")
    assert hook.load("C1") and store.presence(board.id)["codex-cccc"]["state"] == "active"
    if fast_stop:
        store.post(key, "user", "@acorn check again")
        assert [sid for sid, _, _ in wake_service.due(store, wake_service.codex_threads())] == ["C1"]

    hook.save("C1", {**state, "waking_until": time.time() - 1})          # a stale flag doesn't pin it forever
    run("session-end", {"session_id": "C1"}, monkeypatch, capsys, client="codex")
    assert not hook.load("C1") and store.presence(board.id)["codex-cccc"]["state"] == "left"


def test_the_link_keeps_the_key_for_board_reattachment(env, monkeypatch, capsys):
    store, board, key = env
    made = [{"type": "text", "text": f"[{board.id} you=codex-cccc]\nkey {key} (share it)"}]
    run("post-tool", {"session_id": "C2", "tool_name": "mcp__huddlehut__create_board", "tool_response": made},
        monkeypatch, capsys, client="codex")
    assert hook.load("C2")["key"] == key


def test_wake_tickets_work_once_on_their_board_while_fresh(env, monkeypatch):
    store, board, key = env
    other, _ = store.create_board("other", "repo", "claude-code-aaaa")
    t = store.issue_ticket(board.id, "codex-cccc")
    assert store.redeem_ticket(t, other.id) is None                        # another board: no, and it's spent
    t = store.issue_ticket(board.id, "codex-cccc")
    assert store.redeem_ticket(t, board.id) == "codex-cccc" and store.redeem_ticket(t, board.id) is None
    t = store.issue_ticket(board.id, "codex-cccc")
    monkeypatch.setattr("huddlehut.store.TICKET_TTL", -1)
    assert store.redeem_ticket(t, board.id) is None                         # stale
