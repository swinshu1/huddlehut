"""Account for mixed sessions through the hook, append-only transcript and viewer API."""

import json
import time
from urllib.error import HTTPError

import pytest

from huddlehut import hook
from huddlehut.store import IDLE_AFTER
from test_viewer import get, post, served  # noqa: F401


@pytest.fixture
def usage_board(served, tmp_path, monkeypatch):
    store, base = served
    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "sessions")
    monkeypatch.setenv("HUDDLEHUT_DATABASE_URL", store.url)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    board, _ = store.create_board("release", "parser", "user")

    def sessions(board_id=board.id):
        data = get(f"{base}/api/boards/{board_id}/usage")
        assert "private" not in json.dumps(data) and str(tmp_path) not in json.dumps(data)
        return data["sessions"]

    return store, board, sessions


def join(board, sid, client, agent, path):
    hook.post_tool(dict(session_id=sid, transcript_path=str(path), tool_name="mcp__huddlehut__join_board",
                        tool_response=f"[{board.id} you={agent}]"), client)


def snapshot(total, cached, output):
    counts = dict(input_tokens=total, cached_input_tokens=cached, output_tokens=output, reasoning_output_tokens=1)
    return json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=dict(total_token_usage=counts))))


def context(model):
    return json.dumps(dict(type="turn_context", payload=dict(model=model, instructions="private text")))


def test_usage_tracks_linked_sessions_and_survives_departure(usage_board, tmp_path):
    store, board, sessions = usage_board
    other, _ = store.create_board("other", "parser", "user")
    codex, claude = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    join(board, "first", "codex", "codex-1234", codex)
    join(board, "second", "claude", "claude-code-2345", claude)
    assert [(s["state"], s["input"]) for s in sessions()] == [("active", None)] * 2
    assert sessions(other.id) == []
    with pytest.raises(HTTPError) as exc:
        sessions("absent")
    assert exc.value.code == 404

    def chunk(output):
        counts = dict(input_tokens=100, cache_read_input_tokens=400, cache_creation_input_tokens=60,
                      cache_creation=dict(ephemeral_1h_input_tokens=10), output_tokens=output)
        return json.dumps(dict(type="assistant", message=dict(id="private-id", model="claude-opus-5-5",
                                                              usage=counts, content="private text")))

    codex.write_text("\n".join([context("gpt-6.3-astra"), snapshot(1000, 800, 50), snapshot(1000, 800, 50),
                                context("gpt-5.4"), snapshot(1600, 1000, 70)]))
    claude.write_text(chunk(4) + "\n" + chunk(12) + "\n")
    c, a = sessions()
    assert (a["input"], a["cached"], a["output"]) == (1000, 800, 50)
    assert a["usd"] == pytest.approx((200 * 8 + 800 * .4 + 50 * 40) / 1e6)
    assert (c["input"], c["cached"], c["writes"], c["output"]) == (560, 400, 60, 12)
    assert c["usd"] == pytest.approx((100 * 4 + 400 * .2 + 50 * 5 + 10 * 8 + 12 * 20) / 1e6)
    with codex.open("a") as f:
        f.write("\n")
    with claude.open("a") as f:
        f.write(chunk(12) + "\n")
    c2, a2 = sessions()
    assert c == c2
    assert a2["input"] == 1600 and a2["output"] == 70
    assert a2["usd"] == pytest.approx(a["usd"] + (400 * 2.5 + 200 * .25 + 20 * 15) / 1e6)
    with codex.open("a") as f:
        f.write(context("unpriced") + "\n" + snapshot(1700, 1000, 80) + "\n")
    hook.unlink("first")
    codex.unlink()
    departed = sessions()[1]
    assert departed["state"] == "left" and departed["output"] == 80 and departed["usd"] is None
    assert all("private" not in file.read_text() for file in (tmp_path / "usage").rglob("*.json"))
    claude.unlink()
    hook.unlink("second")
    missing = sessions()[0]
    assert missing["input"] == 560 and missing["incomplete"] and missing["usd"] is None


def test_idle_and_departed_sessions_stay_separate_after_rejoin(usage_board, tmp_path):
    store, board, sessions = usage_board
    agent = "claude-code-1234"
    store.set_nickname(board.id, agent, "mochi")

    def start(sid, count):
        path = tmp_path / f"{sid}.jsonl"
        path.write_text(json.dumps(dict(type="assistant", message=dict(
            id="msg", model="claude-haiku-4-5", usage=dict(input_tokens=count, output_tokens=10)))) + "\n")
        join(board, sid, "claude", agent, path)
        return path

    path = start("first", 100)
    store.db.execute("UPDATE presence SET seen_at=? WHERE board_id=? AND agent=?",
                     (time.time() - IDLE_AFTER - 60, board.id, agent))
    idle, = sessions()
    assert idle["state"] == "idle" and idle["input"] == 100
    hook.session_end({"session_id": "first"}, "claude")
    path.unlink()
    assert sessions() == [dict(idle, state="left")]

    store.touch(board.id, agent)
    start("second", 200)
    rows = sessions()
    assert len(rows) == 2 and len({s["session"] for s in rows}) == 2
    assert {(s["agent"], s["state"], s["input"]) for s in rows} == {(agent, "left", 100), (agent, "active", 200)}
    assert sessions() == rows


def test_viewer_end_preserves_usage_before_the_panel_opens(usage_board, served, tmp_path):
    store, board, sessions = usage_board
    _, base = served
    agent, sid = "codex-1234", "12345678-1234-1234-1234-123456789abc"
    store.set_nickname(board.id, agent, "mochi")
    path = tmp_path / f"rollout-{sid}.jsonl"
    path.write_text(context("gpt-5.4") + "\n" + snapshot(200, 0, 10) + "\n")
    join(board, sid, "codex", agent, path)
    assert post(f"{base}/api/boards/{board.id}/agents/{agent}/end", {"X-Huddlehut": "1"}) == {"ok": True}
    archived = path.rename(tmp_path / "archived.jsonl")
    row, = sessions()
    assert (row["agent"], row["state"], row["input"], row["output"]) == (agent, "left", 200, 10)
    assert row["usd"] == pytest.approx(.00065) and sid not in json.dumps(row)
    assert all(sid not in file.read_text() for file in (tmp_path / "usage").rglob("*.json"))

    archived.rename(path)
    with path.open("a") as f:
        print(snapshot(400, 0, 30), file=f)
    assert sessions() == [row]  # the hook still exists, but the member has left
    store.touch(board.id, agent)
    join(board, sid, "codex", agent, path)
    resumed, = sessions()
    assert resumed["session"] == row["session"] and resumed["state"] == "active" and resumed["input"] == 400


def test_usage_includes_members_without_a_local_session(usage_board):
    store, board, sessions = usage_board
    for agent in ("codex-1111", "codex-2222", "claude-code-3333"):
        store.touch(board.id, agent)
    store.db.execute("UPDATE presence SET seen_at=? WHERE board_id=? AND agent='codex-2222'",
                     (time.time() - IDLE_AFTER - 60, board.id))
    store.end_session(board.id, "claude-code-3333")
    rows = sessions()
    assert sorted((s["agent"], s["state"]) for s in rows) == [
        ("claude-code-3333", "left"), ("codex-1111", "active"), ("codex-2222", "idle")]
    for row in rows:
        assert row["incomplete"] and row["models"] == []
        assert all(row[key] is None for key in ("session", "input", "cached", "writes", "output", "usd"))


def test_counter_restart_and_dated_models(tmp_path):
    from huddlehut.usage import scan, summary

    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps(dict(type="assistant", message=dict(
        id="m", model="claude-haiku-4-5-20251001", usage=dict(input_tokens=1000, output_tokens=100)))) + "\n")
    assert summary(scan(path, {}))["usd"] == pytest.approx(.0015)
    with path.open("w") as f:
        for model, hits, output in [("gpt-6.3-astra", 800, 20), ("/local/models/test", 0, 5)]:
            print(context(model), snapshot(1100, hits, output), sep="\n", file=f)
    result = summary(scan(path, {}))
    assert result["incomplete"] and result["usd"] is None
    assert result["models"] == ["gpt-6.3-astra", "unknown"]


def test_shared_transcript_and_concurrent_departure(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from huddlehut import usage

    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "sessions")
    path = tmp_path / "parent.jsonl"
    board = "b_fedcba98"
    parent = dict(me="codex-1234", board=board, client="codex", transcript=str(path))
    hook.save("parent", parent)
    hook.save("worker", parent | dict(me="codex-aaaa", parent="parent"))

    def append(count):
        with path.open("a") as f:
            print(snapshot(count, 0, 1), file=f)

    scanned, resume = Event(), Event()
    original = usage.scan

    def delayed(path, state):
        data = original(path, state)
        scanned.set()
        assert resume.wait(timeout=5)
        return data

    append(100)
    monkeypatch.setattr(usage, "scan", delayed)
    with ThreadPoolExecutor(2) as pool:
        viewer = pool.submit(usage.board_usage, board)
        assert scanned.wait(timeout=5)
        append(200)
        exit_hook = pool.submit(hook.unlink, "parent")
        resume.set()
        viewer.result()
        exit_hook.result()
    counts = usage.board_usage(board)
    assert [s["input"] for s in counts] == [200, None]
