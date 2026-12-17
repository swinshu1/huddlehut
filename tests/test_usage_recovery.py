"""Recover only verified board sessions when a hook did not leave a checkpoint."""

import json
import uuid
from unittest.mock import patch

from huddlehut import usage
from test_usage import context, join, snapshot, usage_board  # noqa: F401
from test_viewer import served  # noqa: F401


def write(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for record in records:
            print(record if isinstance(record, str) else json.dumps(record), file=f)


def codex(tmp_path, store, board, agent, marker, *, result_id="call"):
    sid = str(uuid.uuid4())
    store.identity(f"codex:{sid}", agent)
    store.touch(board.id, agent)
    path = tmp_path / ".codex/sessions/2026/01/01" / f"rollout-test-{sid}.jsonl"
    output = json.dumps(dict(result=dict(value=dict(content=[dict(text=marker)]))))
    write(path, dict(type="session_meta", payload=dict(id=sid)), context("gpt-5.4"), snapshot(100, 10, 20),
          dict(type="response_item", payload=dict(type="custom_tool_call", call_id="call",
                                                  input="await tools['mcp__huddlehut__' + name]({})")),
          dict(type="response_item", payload=dict(type="custom_tool_call_output", call_id=result_id, output=output)))
    return path, sid


def test_verified_history_stops_at_departure_and_does_not_duplicate_a_new_hook(usage_board, tmp_path):
    store, board, sessions = usage_board
    agent = "codex-1234"
    path, sid = codex(tmp_path, store, board, agent, f"[{board.id} you={agent}]")
    local, cli = "local_" + str(uuid.uuid4()), str(uuid.uuid4())
    worker = "claude-code-1234"
    store.identity(f"claude-code:{local}", worker)
    store.touch(board.id, worker)
    store.end_session(board.id, worker)
    meta = tmp_path / "Library/Application Support/Claude/claude-code-sessions/org/user" / f"{local}.json"
    write(meta, dict(cliSessionId=cli))
    log = tmp_path / ".claude/projects/one" / f"{cli}.jsonl"
    msg = dict(model="claude-haiku-4-5", usage=dict(input_tokens=200, output_tokens=30))
    call = dict(type="tool_use", id="request", name="mcp__plugin_huddlehut_board__join_board")
    result = dict(type="tool_result", tool_use_id="request", content=[dict(text=f"[{board.id} you={worker}]")])
    write(log, dict(type="assistant", sessionId=cli, timestamp="2020-01-01T00:00:00Z",
                    message=dict(id="private", content=[call], **msg)),
          dict(type="user", sessionId=cli, message=dict(content=[result])),
          dict(type="assistant", sessionId=cli, timestamp="2099-01-01T00:00:00Z", message=dict(id="later", **msg)))
    departed, active = sessions()
    assert (departed["state"], departed["input"], departed["output"]) == ("left", 200, 30)
    assert (active["state"], active["input"], active["output"]) == ("active", 100, 20)
    assert all(row["usd"] is not None for row in (departed, active))
    assert not any(value in json.dumps([departed, active]) for value in (sid, local, cli))
    assert not (tmp_path / "usage").exists()

    with patch.object(usage, "_matches", side_effect=AssertionError("already verified")):
        assert sessions() == [departed, active]
    write(path, snapshot(160, 10, 50))
    assert sessions()[1]["input"] == 160
    join(board, sid, "codex", agent, path)
    latest = sessions()
    assert len(latest) == 2 and latest[1]["session"] == active["session"] and latest[1]["input"] == 160


def test_wrong_board_unpaired_results_and_quoted_markers_stay_unavailable(usage_board, tmp_path):
    store, board, sessions = usage_board
    other, _ = store.create_board("other", "parser", "user")
    path, _ = codex(tmp_path, store, board, "codex-1111", f"[{other.id} you=codex-1111]")
    write(path, dict(type="response_item", payload=dict(type="message", content=f"[{board.id} you=codex-1111]")))
    codex(tmp_path, store, board, "codex-2222", f"[{board.id} you=codex-2222]", result_id="different")
    codex(tmp_path, store, board, "codex-3333", f"[{board.id} you=codex-4444]")
    codex(tmp_path, store, board, "codex-4444", f"quoted: [{board.id} you=codex-4444]")
    missing = sessions()
    assert len(missing) == 4 and all(row["session"] is None and row["input"] is None for row in missing)
    with patch.object(usage, "_matches", side_effect=AssertionError("already checked")):
        assert sessions() == missing


def test_only_the_recorded_session_can_establish_membership_and_contribute_usage(usage_board, tmp_path):
    store, board, sessions = usage_board
    agent = "codex-aaaa"
    path, sid = codex(tmp_path, store, board, agent, f"[{board.id} you={agent}]")
    transcript = path.read_text()
    parent = transcript.replace(sid, str(uuid.uuid4())).replace(snapshot(100, 10, 20), snapshot(900, 0, 90))
    path.write_text(parent + transcript.splitlines()[0] + "\n")
    assert sessions()[0]["input"] is None
    path.write_text(parent + transcript)
    assert sessions()[0]["input"] == 100
    store.end_session(board.id, agent)
    assert sessions()[0]["input"] is None  # no timestamps for these samples
