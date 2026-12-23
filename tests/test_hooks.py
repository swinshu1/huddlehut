import io
import json
import re
import threading
import time
from pathlib import Path

import pytest

from huddlehut import hook


@pytest.fixture
def env(db_url, store, tmp_path, monkeypatch):
    monkeypatch.setenv("HUDDLEHUT_DATABASE_URL", db_url)
    monkeypatch.setattr(hook, "HOME", tmp_path / "home")
    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "home" / "sessions")
    monkeypatch.setattr(hook, "INTERVAL", 0)
    monkeypatch.setattr(hook, "WAIT_GRACE", 0)
    monkeypatch.setattr(hook, "WAIT_POLL", 0.1)
    board, key = store.create_board("parser", "repo", "claude-code-aaaa")
    return store, board, key


def run(event, payload, monkeypatch, capsys, client="claude"):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = hook.main([event, "--client", client])
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else None), out.err


def link(board, monkeypatch, capsys, sid="S1", me="claude-code-aaaa"):
    resp = [{"type": "text", "text": f"[{board.id} you={me}]\nparser [repo]\nlast_id=0"}]
    return run("post-tool", {"session_id": sid, "tool_name": "mcp__plugin_huddlehut_board__join_board",
                             "tool_response": resp}, monkeypatch, capsys)


def bash(sid="S1"):
    return {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_response": {}}


def test_unlinked_session_gets_nothing(env, monkeypatch, capsys):
    store, board, key = env
    store.post(key, "codex-bbbb", "@aaaa hello")
    assert run("post-tool", bash("other"), monkeypatch, capsys)[1] is None


def test_linked_session_gets_new_messages_once(env, monkeypatch, capsys):
    store, board, key = env
    assert link(board, monkeypatch, capsys)[1] is None   # board tool result already had the messages
    store.post(key, "claude-code-aaaa", "my own post")
    fyi = store.post(key, "codex-bbbb", "@aaaa a quiet detail", "note", delivery="fyi")
    store.post(key, "codex-bbbb", "unrelated update", "status")
    store.post(key, "codex-bbbb", "@aaaa tests green", "result", delivery="update")
    _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    ctx = out["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse"
    assert "bbbb/result: @aaaa tests green" in ctx["additionalContext"]
    assert "unrelated update" not in ctx["additionalContext"]
    assert "my own post" not in ctx["additionalContext"]
    assert fyi.content not in ctx["additionalContext"]
    assert run("post-tool", bash(), monkeypatch, capsys)[1] is None          # not delivered twice
    assert store.unread(board.id, "claude-code-aaaa") == []                 # the MCP server agrees
    assert fyi in store.all_messages(board.id)                               # FYIs remain on the board


def test_concurrent_saves_keep_session_readable(env, monkeypatch, capsys):
    _, board, _ = env
    link(board, monkeypatch, capsys)
    path = hook._state_path("S1")
    original_replace = Path.replace
    first_at_replace = threading.Event()
    second_done = threading.Event()

    def delayed_replace(self, target):
        if threading.current_thread() is worker:
            first_at_replace.set()
            assert second_done.wait(5)
            return original_replace(self, target)
        result = original_replace(self, target)
        second_done.set()
        return result

    monkeypatch.setattr(Path, "replace", delayed_replace)
    first_state = {"board": board.id, "me": "claude-code-aaaa", "checked": 1}
    second_state = {"board": board.id, "me": "claude-code-aaaa", "checked": 2}
    errors = []

    def first_save():
        try:
            hook.save("S1", first_state)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=first_save)
    worker.start()
    assert first_at_replace.wait(5)
    hook.save("S1", second_state)
    worker.join(5)

    assert not worker.is_alive()
    assert not errors
    assert hook.load("S1") in (first_state, second_state)
    assert not list(path.parent.glob(f"{path.name}.*.tmp"))


def test_throttled_between_checks(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    run("post-tool", bash(), monkeypatch, capsys)        # first call after joining always checks
    monkeypatch.setattr(hook, "INTERVAL", 100)
    store.post(key, "codex-bbbb", "@aaaa review the lexer")
    assert run("post-tool", bash(), monkeypatch, capsys)[1] is None


@pytest.mark.parametrize("client,me", [("codex", "codex-aaaa"), ("claude", "claude-code-aaaa")])
def test_working_tracks_tool_turns_and_stop_continuations(env, monkeypatch, capsys, client, me):
    from huddlehut.store import SERVER_LEVEL

    store, board, key = env
    store.set_nickname(board.id, me, "ash")
    link(board, monkeypatch, capsys, me=me)
    monkeypatch.setattr(hook, "INTERVAL", 100)

    def member():
        return store.presence(board.id)[me]

    def stop(**fields):
        return run("stop", {"session_id": "S1", **fields}, monkeypatch, capsys, client)[1]

    assert not member()["working"]
    store.touch(board.id, me, level=SERVER_LEVEL)  # the MCP tool starts the turn
    assert member()["working"]
    run("post-tool", bash(), monkeypatch, capsys, client)
    seen = member()["seen_at"]
    assert stop() is None and not member()["working"] and member()["seen_at"] == seen
    store.set_model(board.id, me, "example")
    assert not member()["working"]

    run("post-tool", bash(), monkeypatch, capsys, client)  # new turn inside the throttle window
    assert member()["working"]
    assert stop(last_assistant_message="Should I publish?") is None
    assert member()["waiting"] and not member()["working"]
    store.post(key, "user", "@ash check the release notes", delivery="action")
    assert stop()["decision"] == "block" and member()["working"]
    assert stop(stop_hook_active=True) is None and not member()["working"]

    store.touch(board.id, me, level=SERVER_LEVEL)
    store.end_session(board.id, me)
    stop(last_assistant_message="Should I publish?")
    assert member()["state"] == "left" and not member()["working"] and not member()["waiting"]


def test_closed_board_unlinks(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    store.close_board(key, "codex-bbbb")
    _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    assert "was closed" in out["hookSpecificOutput"]["additionalContext"]
    assert hook.load("S1") == {}


def test_leave_unlinks_until_explicit_rejoin(env, monkeypatch, capsys):
    store, board, key = env
    me = "claude-code-aaaa"
    store.set_nickname(board.id, me, "ash")
    link(board, monkeypatch, capsys, me=me)
    leave = {"session_id": "S1", "tool_name": "mcp__plugin_huddlehut_board__leave_board"}
    run("post-tool", {**leave, "tool_response": "error: invalid board key"}, monkeypatch, capsys)
    assert hook.load("S1")["board"] == board.id

    store.end_session(board.id, me, by=me)
    run("post-tool", {**leave, "tool_response": "Left."}, monkeypatch, capsys)
    assert hook.load("S1") == {}
    run("post-tool", bash(), monkeypatch, capsys)
    assert store.presence(board.id)[me]["state"] == "left"

    store.touch(board.id, me)
    link(board, monkeypatch, capsys, me=me)
    store.post(key, "codex-bbbb", "@ash ready for review")
    _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    assert "ready for review" in out["hookSpecificOutput"]["additionalContext"]


def test_stop_continues_only_for_things_that_need_me(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    mine = store.post(key, "claude-code-aaaa", "Pratt parser?", "question")
    store.post(key, "codex-bbbb", "fyi lunch", "note")
    assert run("stop", {"session_id": "S1"}, monkeypatch, capsys)[1] is None  # chatter doesn't keep it going

    store.post(key, "codex-bbbb", "thanks", "answer", reply_to=mine.id)
    assert run("stop", {"session_id": "S1"}, monkeypatch, capsys)[1] is None  # routine replies stay on the board
    store.post(key, "codex-bbbb", "@aaaa please apply that choice", "answer", reply_to=mine.id, delivery="action")
    _, out, _ = run("stop", {"session_id": "S1", "stop_hook_active": True}, monkeypatch, capsys)
    assert out is None                                                       # loop guard
    _, out, _ = run("stop", {"session_id": "S1"}, monkeypatch, capsys)
    assert out == {"decision": "block", "reason": hook.WAKE_NOTICE}
    assert [m.content for m in store.unread(board.id, "claude-code-aaaa")] == ["fyi lunch", "thanks", "@aaaa please apply that choice"]
    assert run("stop", {"session_id": "S1"}, monkeypatch, capsys)[1] is None

    store.post(key, "codex-bbbb", "@aaaa who owns ast.py?", "question")
    _, out, _ = run("stop", {"session_id": "S1"}, monkeypatch, capsys, client="codex")
    assert out == {"decision": "block", "reason": hook.WAKE_NOTICE}
    assert store.unread(board.id, "claude-code-aaaa")[-1].content == "@aaaa who owns ast.py?"


def test_codex_wake_resume_leaves_the_inbox_for_the_tool(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    hook.save("S1", {**hook.load("S1"), "waking_until": time.time() + 30})
    ping = store.post(key, "codex-bbbb", "@aaaa review the parser")
    for i in range(5):
        store.post(key, "codex-bbbb", f"Update {i}")
    event = {"session_id": "S1", "source": "resume"}
    assert run("session-start", event, monkeypatch, capsys, client="codex")[1] is None
    hook.save("S1", {**hook.load("S1"), "notified": ping.id, "waking_until": 0})
    event["source"] = "compact"
    _, out, _ = run("session-start", event, monkeypatch, capsys, client="codex")
    assert out["hookSpecificOutput"]["additionalContext"] == hook.WAKE_NOTICE
    assert store.unread(board.id, "claude-code-aaaa")[0].id == ping.id


def test_busy_board_prioritizes_the_user_without_dropping_backlog(env, monkeypatch, capsys):
    from huddlehut.viewer import Viewer

    store, board, key = env
    me = "claude-code-aaaa"
    link(board, monkeypatch, capsys)
    store.set_nickname(board.id, me, "ash")
    store.set_cursor(board.id, me, 0)
    answer = Viewer(store).answer_session(board.id, me, "Use the revised spec")["id"]
    for i in range(25):
        store.post(key, "codex-bbbb", f"@ash step {i} " + "x" * 600, "result")
    run("session-start", {"session_id": "S1", "source": "compact"}, monkeypatch, capsys)
    assert store.unread(board.id, me)[0].id == answer
    _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    assert "Use the revised spec" in out["hookSpecificOutput"]["additionalContext"]
    assert len(store.unread(board.id, me)) == 25
    seen = []
    while store.unread(board.id, me):
        _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
        text = out["hookSpecificOutput"]["additionalContext"]
        assert "Use the revised spec" not in text
        seen.extend(re.findall(r"step (\d+) x{600}", text))
    assert seen == [str(i) for i in range(25)]


@pytest.mark.parametrize("source", ["compact", "resume"])
def test_session_start_restores_personal_context_without_chatter(env, monkeypatch, capsys, source):
    store, board, key = env
    link(board, monkeypatch, capsys)
    store.set_goal(board.id, "Ship the parser")
    store.post(key, "claude-code-aaaa", "Which grammar?", "question")
    store.post(key, "codex-bbbb", "tests in tests/parser", "status")
    store.post(key, "codex-bbbb", "@bbbb check the lexer")
    ping = store.post(key, "codex-bbbb", "@aaaa verify spans")
    assert run("session-start", {"session_id": "S1", "source": "startup"}, monkeypatch, capsys)[1] is None
    _, out, _ = run("session-start", {"session_id": "S1", "source": source}, monkeypatch, capsys)
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "claude-code-aaaa" in text and "Ship the parser" in text and "Which grammar?" in text
    assert "tests in tests/parser" not in text and "check the lexer" not in text
    assert f"#{ping.id}" in text and ping.content not in text
    assert ping in store.unread(board.id, "claude-code-aaaa")


def test_wait_wakes_on_a_substantive_answer_to_a_question(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    monkeypatch.setattr(hook, "WAIT_SECONDS", 10)
    q = store.post(key, "claude-code-aaaa", "need review of #3", "question")
    from huddlehut.store import Store
    threading.Timer(0.5, lambda: Store(store.url).post(key, "codex-bbbb", "looks good", "answer", reply_to=q.id)).start()
    assert run("wait", {"session_id": "S1"}, monkeypatch, capsys) == (2, None, hook.WAKE_NOTICE + "\n")
    assert "read_messages()" in hook.WAKE_NOTICE and '"ok"' not in hook.WAKE_NOTICE
    assert "read_messages(check_questions=True)" in hook.WAKE_NOTICE and "first asker" in hook.WAKE_NOTICE
    assert [m.content for m in store.unread(board.id, "claude-code-aaaa")] == ["looks good"]
    _, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    assert "looks good" in out["hookSpecificOutput"]["additionalContext"]
    assert not store.unread(board.id, "claude-code-aaaa")


def test_wait_and_stop_signal_each_urgent_post_once_without_consuming_it(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    me = "claude-code-aaaa"
    cursor = store.get_cursor(board.id, me)
    session = {"session_id": "S1"}
    first = store.post(key, "codex-bbbb", "@aaaa check parser")
    assert run("stop", session, monkeypatch, capsys)[1]["reason"] == hook.WAKE_NOTICE
    note = store.post(key, "codex-bbbb", "still working")
    monkeypatch.setattr(hook, "WAIT_SECONDS", 0.2)
    assert run("wait", session, monkeypatch, capsys) == (0, None, "")
    monkeypatch.setattr(hook, "WAIT_SECONDS", 10)
    second = store.post(key, "codex-bbbb", "@aaaa new issue")
    assert run("wait", session, monkeypatch, capsys) == (2, None, hook.WAKE_NOTICE + "\n")
    assert run("stop", session, monkeypatch, capsys) == (0, None, "")
    assert store.get_cursor(board.id, me) == cursor
    assert store.unread(board.id, me) == [first, note, second]


def test_wait_steps_aside_when_agent_resumes(env, monkeypatch, capsys):
    store, board, key = env
    link(board, monkeypatch, capsys)
    monkeypatch.setattr(hook, "WAIT_SECONDS", 10)

    def resume():
        st = hook.load("S1")
        st["active"] = st.get("active", 0) + 1e9
        hook.save("S1", st)

    threading.Timer(0.3, resume).start()
    code, _, _ = run("wait", {"session_id": "S1"}, monkeypatch, capsys)
    assert code == 0


def test_hook_errors_never_escape(env, monkeypatch, capsys):
    store, board, key = env
    hook.save("S1", {"board": "b_deadbeef", "me": "x", "checked": 0})
    code, out, _ = run("post-tool", bash(), monkeypatch, capsys)
    assert code == 0 and out is None
    assert "no board b_deadbeef" in (hook.HOME / "hook.log").read_text()


def test_text_tool_input_is_fine(env, monkeypatch, capsys):
    """Codex sends freeform tools' input (code-mode scripts, apply_patch) as text, not a dict."""
    store, board, key = env
    link(board, monkeypatch, capsys, sid="T1", me="codex-c044")
    store.post(key, "claude-code-aaaa", "@codex-c044 rebase on main", "note")
    _, delivered, _ = run("post-tool", {"session_id": "T1", "tool_name": "exec", "tool_input": "text(1)",
                                        "tool_response": "1"}, monkeypatch, capsys, client="codex")
    assert "rebase on main" in delivered["hookSpecificOutput"]["additionalContext"]
    assert run("pre-tool", {"session_id": "T1", "tool_name": "apply_patch", "tool_input": "*** Begin Patch"},
               monkeypatch, capsys, client="codex")[1] is None


def test_hook_trace_switch_file(env, monkeypatch, capsys):
    hook.HOME.mkdir(parents=True, exist_ok=True)
    run("post-tool", bash("S9"), monkeypatch, capsys)
    assert not (hook.HOME / "hook-trace.jsonl").exists()
    (hook.HOME / "hook-trace").touch()
    run("post-tool", bash("S9"), monkeypatch, capsys, client="codex")
    entry = json.loads((hook.HOME / "hook-trace.jsonl").read_text())
    assert (entry["event"], entry["client"], entry["input"]["tool_name"]) == ("post-tool", "codex", "Bash")


def test_a_restarted_codex_board_server_is_told_how_to_get_its_name_back(env, monkeypatch, capsys):
    """Codex can't tell a board server which thread it serves, so a thread whose server restarted comes back
    as a new agent. The hook sees it on the next board call and hands over a ticket to become the old one."""
    store, board, key = env
    def join(me):
        return run("post-tool", {"session_id": "T1", "tool_name": "mcp__huddlehut__join_board",
                                 "tool_input": {"key": key, "nickname": "otter"},
                                 "tool_response": [{"type": "text", "text": f"[{board.id} you={me}]"}]},
                   monkeypatch, capsys, client="codex")[1]
    assert join("codex-af18") is None
    store.set_nickname(board.id, "codex-af18", "otter")

    out = join("codex-9999")                                                 # the app restarted
    hint = out["hookSpecificOutput"]["additionalContext"]
    ticket = re.search(rf"join_board\(key='{key}', nickname='otter', ticket='(wk_[\w-]+)'\)", hint).group(1)
    assert "came back as someone new (codex-9999)" in hint and hook.load("T1")["me"] == "codex-af18"
    again = join("codex-9999")["hookSpecificOutput"]["additionalContext"]
    assert ticket in again                                                   # one ticket, not one per call
    assert store.redeem_ticket(ticket, board.id) == "codex-af18"

    assert join("codex-af18") is None                                        # it rejoined as otter
    assert "restart_nags" not in hook.load("T1") and "ticket" not in hook.load("T1")
    for _ in range(2):
        join("codex-7777")
    assert join("codex-7777") is None and hook.load("T1")["me"] == "codex-7777"   # ignored twice: follow it
