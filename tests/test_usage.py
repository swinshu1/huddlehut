"""Account for mixed sessions through the hook, append-only transcript and viewer API."""

import json
from urllib.error import HTTPError

import pytest

from huddlehut import hook
from test_viewer import get, served  # noqa: F401


def test_usage_tracks_linked_sessions_and_survives_departure(served, tmp_path, monkeypatch):
    store, base = served
    board, _ = store.create_board("release", "parser", "user")
    other, _ = store.create_board("other", "parser", "user")
    url = f"{base}/api/boards/{board.id}/usage"
    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "sessions")
    monkeypatch.setenv("HUDDLEHUT_DATABASE_URL", store.url)

    def join(sid, client, agent, path):
        hook.post_tool(dict(session_id=sid, transcript_path=str(path), tool_name="mcp__huddlehut__join_board",
                            tool_response=f"[{board.id} you={agent}]"), client)

    codex, claude = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    join("first", "codex", "codex-1234", codex)
    join("second", "claude", "claude-code-2345", claude)
    assert all(s["input"] is None for s in get(url)["sessions"])
    assert get(f"{base}/api/boards/{other.id}/usage") == {"sessions": []}
    with pytest.raises(HTTPError) as exc:
        get(base + "/api/boards/absent/usage")
    assert exc.value.code == 404

    def snapshot(total, cached, output):
        counts = dict(input_tokens=total, cached_input_tokens=cached, output_tokens=output, reasoning_output_tokens=1)
        return json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=dict(total_token_usage=counts))))

    def context(model):
        return json.dumps(dict(type="turn_context", payload=dict(model=model, instructions="private text")))

    def chunk(output):
        counts = dict(input_tokens=100, cache_read_input_tokens=400, cache_creation_input_tokens=60,
                      cache_creation=dict(ephemeral_1h_input_tokens=10), output_tokens=output)
        return json.dumps(dict(type="assistant", message=dict(id="private-id", model="claude-opus-5-5",
                                                              usage=counts, content="private text")))

    codex.write_text("\n".join([context("gpt-6.3-astra"), snapshot(1000, 800, 50), snapshot(1000, 800, 50),
                                context("gpt-5.4"), snapshot(1600, 1000, 70)]))
    claude.write_text(chunk(4) + "\n" + chunk(12) + "\n")
    c, a = get(url)["sessions"]
    assert (a["input"], a["cached"], a["output"]) == (1000, 800, 50)
    assert a["usd"] == pytest.approx((200 * 8 + 800 * .4 + 50 * 40) / 1e6)
    assert (c["input"], c["cached"], c["writes"], c["output"]) == (560, 400, 60, 12)
    assert c["usd"] == pytest.approx((100 * 4 + 400 * .2 + 50 * 5 + 10 * 8 + 12 * 20) / 1e6)
    with codex.open("a") as f:
        f.write("\n")
    with claude.open("a") as f:
        f.write(chunk(12) + "\n")
    c2, a2 = get(url)["sessions"]
    assert c == c2
    assert a2["input"] == 1600 and a2["output"] == 70
    assert a2["usd"] == pytest.approx(a["usd"] + (400 * 2.5 + 200 * .25 + 20 * 15) / 1e6)
    with codex.open("a") as f:
        f.write(context("unpriced") + "\n" + snapshot(1700, 1000, 80) + "\n")
    hook.unlink("first")
    codex.unlink()
    data = get(url)
    assert data["sessions"][1]["output"] == 80 and data["sessions"][1]["usd"] is None
    assert "private" not in json.dumps(data) and str(tmp_path) not in json.dumps(data)
    assert all("private" not in file.read_text() for file in (tmp_path / "usage").rglob("*.json"))
    claude.unlink()
    hook.unlink("second")
    missing = get(url)["sessions"][0]
    assert missing["input"] == 560 and missing["incomplete"] and missing["usd"] is None


def test_counter_restart_and_dated_models(tmp_path):
    from huddlehut.usage import scan, summary

    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps(dict(type="assistant", message=dict(
        id="m", model="claude-haiku-4-5-20251001", usage=dict(input_tokens=1000, output_tokens=100)))) + "\n")
    assert summary(scan(path, {}))["usd"] == pytest.approx(.0015)
    with path.open("w") as f:
        for model, hits, output in [("gpt-6.3-astra", 800, 20), ("/local/models/test", 0, 5)]:
            print(json.dumps(dict(type="turn_context", payload=dict(model=model))), file=f)
            counts = dict(input_tokens=1100, cached_input_tokens=hits, output_tokens=output)
            print(json.dumps(dict(type="event_msg", payload=dict(
                type="token_count", info=dict(total_token_usage=counts)))), file=f)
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
            print(json.dumps(dict(type="event_msg", payload=dict(type="token_count", info=dict(
                total_token_usage=dict(input_tokens=count, output_tokens=1))))), file=f)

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
