from types import SimpleNamespace

import pytest

from huddlehut import compact as C
from huddlehut.distill import signal_messages
from huddlehut.store import BoardError, Store


class FakeClient:
    def __init__(self, text="Decisions: summary v1"):
        self.calls = []
        self.text = text
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", stop_details=None,
                               content=[SimpleNamespace(type="text", text=self.text)])


class Boom:
    beta = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(RuntimeError("no key"))))


def view(store, key, client=None):
    return C.join_board(store.path, key, client=client or FakeClient())[0]


def test_view_builds_itself_from_message_types_without_a_model(store):
    board, key = store.create_board("parser", "repo", "a", goal="ship")
    store.post(key, "claude", "starting lexer; own src/lexer/*", "status")
    store.post(key, "codex", "writing tests", "status")
    store.post(key, "claude", "lexer done; now parser; own src/parser/*", "status")
    q = store.post(key, "codex", "spans on AST nodes?", "question")
    q2 = store.post(key, "codex", "CI image?", "question")
    store.post(key, "claude", "yes, spans everywhere", "answer", reply_to=q.id)
    store.post(key, "claude", "Pratt parser: simpler precedence", "decision")
    for i in range(5):
        store.post(key, "codex", f"chatter {i}", "note")
    store.post(key, "codex", "regex lexer was 4x slower", "deadend")

    client = FakeClient()
    out = view(store, key, client)
    assert client.calls == []
    now = out.split("Now:\n")[1].split("\n\n")[0] if "\n\n" in out else out.split("Now:\n")[1]
    assert "lexer done; now parser" in out and "starting lexer" not in out    # status superseded
    assert "writing tests" in out
    assert f"#{q2.id} codex/question: CI image?" in out.split("Open:")[1].split("Log:")[0]
    assert "spans on AST nodes?" in out.split("Log:")[1]                       # answered -> log
    assert f"re #{q.id}" in out
    assert "chatter 0" not in out and "chatter 4" in out and "2 older notes hidden" in out
    assert "regex lexer was 4x slower" in out and "Pratt parser" in out


def test_join_keeps_multiline_open_items_and_the_items_after_them(store):
    board, key = store.create_board("parser", "repo", "claude")
    question = store.post(key, "codex", "## Parser choices\n\n- Keep spans\n- Rebuild spans", "question")
    blocker = store.post(key, "codex", "Waiting on fixtures", "blocker")
    promise = store.post(key, "claude", "Check spans", "promise")
    store.mark_left(board.id, "claude")

    open_text = view(store, key).split("Open:\n", 1)[1]
    assert f"#{question.id} codex/question: {question.content}" in open_text
    assert f"#{blocker.id} codex/blocker: Waiting on fixtures" in open_text
    promise_line = next(line for line in open_text.splitlines() if line.startswith(f"#{promise.id} "))
    assert "claude (left " in promise_line and "/promise: Check spans" in promise_line


def test_long_running_board_gives_each_role_a_handoff_without_a_model(store):
    board, key = store.create_board("Release", "project", "user", goal="Ship the parser")
    for agent, name in (("lead", "ash"), ("coder", "bean"), ("review", "fig"), ("old", "fern")):
        store.set_nickname(board.id, agent, name)
    store.set_coordinators(board.id, ["lead", "review"])
    store.agent_goal(board.id, "lead", "bean", "Prepare Unicode release", None)
    dep = store.add_milestone(board.id, "Export grammar", "user", owner="fig")
    store.add_milestone(board.id, "Update parser", "user", owner="bean", reviewer="fig", depends_on=[dep["id"]])
    store.add_milestone(board.id, "Publish documentation", "user", owner="fern")
    store.add_milestone(board.id, "Check archive", "user", owner="bean", reviewer="fern")
    store.add_milestone(board.id, "Unassigned cleanup", "user")
    store.end_session(board.id, "old")
    store.post(key, "user", "Use the stable ABI only", "decision")
    store.post(key, "coder", "Can we update downstream callers?", "question")
    store.post(key, "lead", "Correction: freeze binary size", "decision")
    ask = store.post(key, "coder", "Send the preview only to the staging queue", "approval")
    store.decide(board.id, ask.id, True, note="only after tests")
    for i in range(45):
        store.post(key, "other", f"Update {i} " + "x" * 650, "result")
    cursor = store.max_message_id(board.id)
    store.set_cursor(board.id, "coder", cursor)
    ping = store.post(key, "review", "@bean run integration checks", delivery="action")

    client = FakeClient()
    text, last = C.join_board(store.url, key, client=client, reader="coder")
    assert not client.calls and len(text) <= C.HANDOFF_CHARS
    assert "Ship the parser" in text and "Prepare Unicode release" in text
    assert "Coordinators: @ash, @fig" in text
    assert "Update parser" in text and "Export grammar" in text and "reviewer @fig" in text
    assert "Check archive" in text and "reviewer unassigned" in text
    assert "Use the stable ABI only" not in text and "freeze binary size" not in text
    assert "Can we update downstream callers?" in text
    assert ask.content in text and f"APPROVED #{ask.id}" in text and "only after tests" in text
    assert "Publish documentation" not in text and "Unassigned cleanup" not in text
    assert last == ping.id and f"#{ping.id}" in text and store.get_cursor(board.id, "coder") == cursor
    assert store.unread(board.id, "coder")[0].id == ping.id

    for agent in ("lead", "review"):
        lead, _ = C.render_view(store, board, reader=agent)
        assert "Unassigned cleanup" in lead and "Publish documentation" in lead and "owner unassigned" in lead
        assert "Check archive" in lead and "reviewer unassigned" in lead and "@fern (left)" not in lead
        assert "Prepare Unicode release" not in lead and "APPROVED" not in lead


def test_handoff_links_overflow_and_keeps_the_review_independent(store):
    board, key = store.create_board("Release", "x", "user")
    store.set_nickname(board.id, "owner", "bean")
    store.set_nickname(board.id, "reviewer", "fig")
    task = store.add_milestone(board.id, "Test API", "user", owner="bean", reviewer="fig")
    store.submit_milestone(board.id, task["id"], "owner", "Owner conclusion")
    questions = [store.post(key, "reviewer", "Question " + str(i) + "x" * 900, "question") for i in range(9)]
    store.post(key, "owner", "Owner conclusion", "result")
    text, _ = C.render_view(store, board, reader="reviewer")
    assert len(text) <= C.HANDOFF_CHARS and "Test API" in text and "revision 1" in text
    assert "Owner conclusion" not in text and "read_messages(ids=[" in text
    assert str(questions[0].id) in text.split("omitted.")[1]


def test_kind_aliases_and_unknown_kinds_dont_error(store):
    _, key = store.create_board("x", "p", "a")
    assert store.post(key, "a", "hi", "plan").kind == "status"
    assert store.post(key, "a", "hi", "update").kind == "note"
    assert store.post(key, "a", "hi", "whatever").kind == "note"
    with pytest.raises(BoardError):
        store.post(key, "a", "hi", "answer", reply_to=9999)


def test_compaction_only_when_log_outgrows_threshold_and_is_incremental(store):
    board, key = store.create_board("x", "p", "a")
    for i in range(40):
        store.post(key, "claude", "status ping " + "x" * 400, "status")  # statuses never need folding
    client = FakeClient()
    view(store, key, client)
    assert client.calls == []

    decisions = [store.post(key, "claude", f"decision {i}: " + "y" * 300, "decision") for i in range(25)]
    out = view(store, key, client)
    assert len(client.calls) == 1 and client.calls[0]["output_config"] == {"effort": "low"}
    prompt = client.calls[0]["messages"][0]["content"]
    assert "decision 0:" in prompt and "decision 24:" not in prompt and "status ping" not in prompt
    assert "Earlier:\nDecisions: summary v1" in out
    assert "decision 24:" in out and "decision 0:" not in out

    view(store, key, client)                       # second joiner reuses it
    assert len(client.calls) == 1

    for i in range(25):
        store.post(key, "codex", f"result {i}: " + "z" * 300, "result")
    client2 = FakeClient("summary v2")
    view(store, key, client2)
    p2 = client2.calls[0]["messages"][0]["content"]
    assert "summary v1" in p2 and "decision 0:" not in p2


def test_answer_to_folded_question_carries_snippet(store):
    board, key = store.create_board("x", "p", "a")
    q = store.post(key, "codex", "should we vendor the grammar?", "question")
    for i in range(25):
        store.post(key, "claude", f"decision {i}: " + "y" * 300, "decision")
    view(store, key)                                # folds; q stays open (not folded)
    store.post(key, "claude", "no, generate it at build time", "answer", reply_to=q.id)
    out = view(store, key)
    assert "Open:" not in out
    assert f"re #{q.id} (should we vendor the grammar?): no, generate it" in out


def test_failure_falls_back_to_capped_log_with_cooldown(store):
    board, key = store.create_board("x", "p", "a")
    for i in range(40):
        store.post(key, "claude", f"decision {i}: " + "y" * 300, "decision")
    out = view(store, key, Boom())
    assert "no key" in store.get_board(board.id).compact_error
    assert f"{40 - C.MAX_LOG} older log entries not yet summarized" in out
    assert "decision 39:" in out and "decision 0:" not in out
    client = FakeClient()
    view(store, key, client)
    assert client.calls == []                       # cooling down
    assert C.compact(store, board.id, client=client, force=True)


def test_one_compactor_at_a_time(store):
    board, key = store.create_board("x", "p", "a")
    for i in range(25):
        store.post(key, "claude", f"decision {i}: " + "y" * 300, "decision")
    assert store.claim_compaction(board.id)
    assert not C.compact(store, board.id, client=FakeClient())
    store.release_compaction(board.id)
    assert C.compact(store, board.id, client=FakeClient())


def test_distill_input_skips_chatter_and_superseded_statuses(store):
    board, key = store.create_board("x", "p", "a")
    store.post(key, "claude", "old status", "status")
    store.post(key, "claude", "final status", "status")
    store.post(key, "codex", "lol", "note")
    store.post(key, "codex", "use WAL mode " + "w" * 800, "decision")
    store.post(key, "codex", "pin base image " + "w" * 800, "decision")
    kept = [m.content[:12] for m in signal_messages(store, board.id)]
    assert kept == ["final status", "use WAL mode", "pin base ima"]


def test_distill_input_keeps_notes_when_nothing_was_typed(store):
    board, key = store.create_board("x", "p", "a")
    store.post(key, "claude", "found the bug in the retry loop", "note")
    assert [m.content for m in signal_messages(store, board.id)] == ["found the bug in the retry loop"]


def test_long_posts_rejected(store):
    _, key = store.create_board("x", "p", "a")
    with pytest.raises(BoardError, match="point to files"):
        store.post(key, "a", "x" * 1001)


def test_old_database_gets_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE boards (id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL,"
               " project TEXT NOT NULL, goal TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL, created_at REAL NOT NULL,"
               " status TEXT NOT NULL DEFAULT 'open', closed_by TEXT, closed_at REAL, outcome TEXT,"
               " distill_status TEXT, distill_error TEXT)")
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, board_id TEXT NOT NULL,"
               " author TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL)")
    db.commit()
    db.close()
    s = Store(path)
    board, key = s.create_board("x", "p", "a")
    q = s.post(key, "a", "q?", "question")
    assert s.post(key, "a", "yes", "answer", reply_to=q.id).reply_to == q.id


def test_stale_claims_table_from_prerelease_is_rebuilt(tmp_path):
    import sqlite3
    path = tmp_path / "pre.db"
    Store(path)  # current schema
    db = sqlite3.connect(path)
    db.execute("DROP TABLE claims")
    db.execute("CREATE TABLE claims (board_id TEXT NOT NULL, path TEXT NOT NULL, agent TEXT NOT NULL,"
               " toplevel TEXT, since REAL NOT NULL, PRIMARY KEY (board_id, path))")
    db.execute("INSERT INTO claims VALUES ('b_1', 'src/a.py', 'x', NULL, 1.0)")
    db.commit()
    db.close()
    s = Store(path)
    board, _ = s.create_board("x", "p", "a")
    assert s.claim(board.id, "a", ["src/b.py"], "/r", lock=True) == []
    rows = {(c["board_id"], c["path"], c["toplevel"], c["locked"]) for c in s.claims("b_1")}
    assert rows == {("b_1", "src/a.py", "", 0)}      # old row kept
