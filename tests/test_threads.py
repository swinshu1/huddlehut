"""Board discussions, including replies and task conversations started by independent sessions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from huddlehut.store import USER, BoardError, Store


def test_discussion_keeps_question_open_until_answered_and_reads_from_any_reply(store):
    board, key = store.create_board("Release", "parser", USER)
    question = store.post(key, USER, "Can we ship?", "question")
    store.set_cursor(board.id, "ash", question.id)
    note = store.post(key, "birch", "Checking fixtures", thread=question.id)
    assert note.reply_to is None and store.open_items(board.id) == [question]
    detail = store.post(key, "ash", "The fixture passed", "result", reply_to=note.id)
    answer = store.post(key, "birch", "Ready", "answer", reply_to=question.id)
    assert detail.thread_id == question.id and detail.reply_to == note.id
    assert not store.open_items(board.id)
    store.close_board(key, USER)
    assert store.thread(board.id, detail.id) == {
        "root": question, "replies": [note, detail, answer], "total": 3, "more": False}
    assert store.get_cursor(board.id, "ash") == question.id


def test_nested_comments_keep_their_parent_without_resolving_requests(store):
    board, key = store.create_board("Release", "parser", USER)
    root = store.post(key, USER, "Ship plan")
    ask = store.post(key, "ash", "Which build?", "question", thread=root.id)
    approval = store.post(key, "birch", "May I test it?", "approval", thread=ask.id)
    comment = store.post(key, USER, "Still checking", thread=approval.id)
    assert store.open_items(board.id) == [ask, approval]
    answer = store.post(key, USER, "Build 3", "answer", reply_to=ask.id)
    assert store.open_items(board.id) == [approval]
    replies = Store(store.url).thread(board.id, comment.id)["replies"]
    assert [m.parent_id for m in replies] == [None, ask.id, approval.id, None]
    assert [m.reply_to for m in replies] == [None, None, None, ask.id]
    assert all(m.thread_id == root.id for m in replies)
    assert replies[-1] == answer


def test_older_pages_keep_the_root_and_full_count_without_gaps(store):
    board, key = store.create_board("Release", "parser", USER)
    root = store.post(key, USER, "Build logs")
    assert store.thread(board.id, root.id) == {"root": root, "replies": [], "total": 0, "more": False}
    replies = [store.post_to(board, "ash", f"Build {i}", "result", thread=root.id) for i in range(103)]
    latest = store.thread(board.id, root.id)
    assert latest["more"] and latest["replies"] == replies[-50:]
    earlier = store.thread(board.id, replies[-1].id, limit=100, before=latest["replies"][0].id)
    assert earlier == {"root": root, "replies": replies[:-50], "total": len(replies), "more": False}
    empty = store.thread(board.id, root.id, before=replies[0].id)
    assert not empty["more"] and not empty["replies"] and empty["total"] == len(replies)
    for options in ({"limit": 0}, {"limit": 101}, {"before": -1}):
        with pytest.raises(BoardError):
            store.thread(board.id, root.id, **options)


def test_stream_summaries_include_older_roots_and_stay_on_the_board(store):
    board, key = store.create_board("Release", "parser", USER)
    other, other_key = store.create_board("Other", "parser", USER)
    foreign = store.post(other_key, USER, "Separate project")
    foreign_reply = store.post(other_key, "ash", "Ready", thread=foreign.id)
    root = store.post(key, USER, "Plan")
    first = store.post(key, "ash", "Draft", thread=root.id)
    second = store.post(key, USER, "Build")
    latest = store.post(key, "ash", "Final", thread=first.id)
    result = store.post(key, "birch", "Passed", thread=second.id)
    page, _ = store.recent_messages(board.id, 2)
    summaries = store.thread_summaries(board.id, [*page, foreign_reply])
    assert summaries == {root.id: {"root": root, "total": 2, "latest": latest},
                         second.id: {"root": second, "total": 1, "latest": result}}
    assert store.thread_summaries(board.id, [first, second]) == {root.id: summaries[root.id]}
    with pytest.raises(BoardError, match="on this board"):
        store.thread(other.id, latest.id)
    with pytest.raises(BoardError, match="on this board"):
        store.post(key, USER, "Wrong board", thread=foreign.id)


def test_upgrade_groups_nested_answers_but_isolates_legacy_handoff_links(store):
    board, key = store.create_board("Release", "parser", USER)
    root = store.post(key, USER, "Question", "question")
    first = store.post(key, "ash", "First", "answer", root.id)
    last = store.post(key, "birch", "Follow-up", "answer", first.id)
    appointment = store.post(key, USER, "Coordinate handoffs", "decision")
    handoff = store.post(key, "huddlehut", "Check assignments", reply_to=appointment.id, delivery="action", target=USER)
    response = store.post(key, USER, "I picked it up", "answer", handoff.id)
    assert handoff.thread_id is None and response.thread_id == handoff.id
    store.db.execute("DROP INDEX messages_thread")
    store.db.execute("DROP INDEX messages_unthreaded")
    store.db.execute("ALTER TABLE messages DROP COLUMN thread_id")
    store.db.execute("ALTER TABLE messages DROP COLUMN parent_id")
    upgraded = Store(store.url)
    assert upgraded.thread(board.id, last.id)["replies"] == [first, last]
    assert upgraded.thread(board.id, response.id)["root"] == handoff
    assert upgraded.thread(board.id, handoff.id)["replies"] == [response]
    assert upgraded.thread(board.id, appointment.id)["total"] == 0


def test_old_session_replies_while_new_server_is_running(store):
    board, key = store.create_board("Release", "parser", USER)
    question = store.post(key, USER, "Can we ship?", "question")

    def old_reply(parent):
        # Already-running clients write reply_to without a thread_id after startup migration.
        return store._one("INSERT INTO messages (board_id, author, kind, content, created_at, reply_to)"
                          " VALUES (?, 'ash', 'answer', 'Ready', 1, ?) RETURNING id", (board.id, parent))["id"]

    answer = old_reply(question.id)
    comment = store.post(key, "fig", "Checking signatures", thread=answer)
    assert comment.thread_id == question.id
    detail = old_reply(comment.id)
    assert store.recent_messages(board.id, 1)[0][0].thread_id == question.id
    last = old_reply(detail)
    assert store.thread(board.id, question.id)["total"] == 4
    page = Store(store.url).thread(board.id, comment.id)
    assert page["root"] == question
    assert [m.id for m in page["replies"]] == [answer, comment.id, detail, last]


def test_concurrent_first_task_posts_start_one_discussion(store):
    board, key = store.create_board("Release", "parser", USER)
    mid = store.add_milestone(board.id, "Ship build", USER)["id"]
    start = Barrier(2)

    def post(conn, author):
        start.wait(timeout=10)
        return conn.post(key, author, f"Update from {author}", task=mid)

    with ThreadPoolExecutor(2) as pool:
        first, second = sorted(pool.map(post, [store, Store(store.url)], ["ash", "birch"]), key=lambda m: m.id)
    assert store._milestone(board.id, mid)["discussion_id"] == first.id
    assert first.thread_id is None and second.thread_id == first.id
    assert first.parent_id is second.parent_id is None
    assert store.thread(board.id, second.id)["replies"] == [second]
