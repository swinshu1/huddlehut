"""Assignment, handoff, correction and release through a shared board on both databases."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from huddlehut.store import USER, BoardError, Store

OWNER, REVIEWER, NEXT = "codex-1a2b", "claude-code-3c4d", "codex-5e6f"


@pytest.fixture
def board(store):
    board, _ = store.create_board("Release", "parser", OWNER)
    for agent, nick in ((OWNER, "mochi"), (REVIEWER, "fig"), (NEXT, "pebble")):
        store.set_nickname(board.id, agent, nick)
    return board.id


def test_review_correction_and_release(store, board):
    mid = store.add_milestone(board, "Check @all cases", USER, owner="@mochi", reviewer="fig")["id"]
    child = store.add_milestone(board, "Publish", USER, owner=NEXT, depends_on=[mid, mid])
    assert child["blocked_by"] == child["depends_on"] == [mid]
    store.set_nickname(board, OWNER, "maple")
    notice, = store.unread(board, OWNER, wake_only=True)
    assert notice.target == OWNER and "@" not in notice.content and f"task(id={mid})" in notice.content
    assert not store.unread(board, NEXT, active_only=True)

    with pytest.raises(BoardError, match="blocked"):
        store.set_milestone_done(board, child["id"], NEXT)
    with pytest.raises(BoardError, match="independent review"):
        store.set_milestone_done(board, mid, OWNER)
    with pytest.raises(BoardError, match="owner"):
        store.submit_milestone(board, mid, REVIEWER, "works")
    with pytest.raises(BoardError, match="evidence"):
        store.submit_milestone(board, mid, OWNER, " ")
    first = store.submit_milestone(board, mid, OWNER, "Parser tests passed")
    assert first["state"] == "review" and first["revision"] == 1
    assert not store.unread(board, OWNER, active_only=True)
    assert store.get_message(notice.id).delivery == "update"
    with pytest.raises(BoardError, match="reviewer"):
        store.review_milestone(board, mid, OWNER, True, "ok", 1)
    with pytest.raises(BoardError, match="feedback"):
        store.review_milestone(board, mid, REVIEWER, False, "", 1)

    returned = store.review_milestone(board, mid, REVIEWER, False, "Add Unicode coverage", 1)
    assert returned["state"] == "changes" and returned["done_at"] is None
    assert store._milestone(board, child["id"])["state"] == "blocked"
    second = store.submit_milestone(board, mid, OWNER, "Unicode fixture passed")
    assert second["revision"] == 2 and second["feedback"] is None
    review, = store.unread(board, REVIEWER, active_only=True)
    assert "r2" in review.content
    with pytest.raises(BoardError, match="stale"):
        store.review_milestone(board, mid, REVIEWER, True, "late", 1)
    completed = store.review_milestone(board, mid, REVIEWER, True, "Verified fixture", 2)
    assert completed["state"] == "done" and completed["done_by"] == OWNER
    assert store._milestone(board, child["id"])["state"] == "ready"
    release, = store.unread(board, NEXT, wake_only=True)
    assert release.target == NEXT and release.delivery == "action"
    assert not store.unread(board, NEXT, wake_only=True, after_id=release.id)
    history = Store(store.url).milestone_histories(board)
    assert [(r["approved"], r["submission"], r["feedback"]) for r in history[mid]] == [
        (False, "Parser tests passed", "Add Unicode coverage"),
        (True, "Unicode fixture passed", "Verified fixture"),
    ]


def test_reassign_invalidates_review_and_keeps_user_requirements(store, board):
    mid = store.add_milestone(board, "Publish", OWNER, owner=OWNER)["id"]
    assert store.all_messages(board) == []  # self-assignment needs no wake
    store.configure_milestone(board, mid, USER, reviewer=REVIEWER)
    store.submit_milestone(board, mid, OWNER, "v1")
    reset = store.configure_milestone(board, mid, USER, reviewer=NEXT)
    assert reset["state"] == "ready" and reset["submission"] is None
    assert not store.unread(board, REVIEWER, active_only=True)
    assert store.milestone_history(board, mid)[0]["invalidated_at"]
    store.submit_milestone(board, mid, OWNER, "v2")
    with pytest.raises(BoardError, match="stale"):
        store.review_milestone(board, mid, NEXT, True, "old", 1)
    store.review_milestone(board, mid, NEXT, False, "missing tests", 2)
    with pytest.raises(BoardError, match="user"):
        store.configure_milestone(board, mid, OWNER, reviewer="")
    store.submit_milestone(board, mid, OWNER, "v3")
    store.review_milestone(board, mid, NEXT, True, "verified", 3)
    reopened = store.set_milestone_done(board, mid, USER, False)
    assert reopened["state"] == "ready" and reopened["feedback"] is None
    with pytest.raises(BoardError, match="user"):
        store.configure_milestone(board, mid, OWNER, reviewer="")
    assert store.submit_milestone(board, mid, OWNER, "v4")["revision"] == 4
    store.delete_milestone(board, mid)
    assert not store.unread(board, NEXT, active_only=True)


def test_reopening_assigned_work_respects_user_reconfiguration(store, board):
    mid = store.add_milestone(board, "Release", NEXT, owner=OWNER)["id"]
    store.set_milestone_done(board, mid, OWNER)
    with pytest.raises(BoardError, match="reopen"):
        store.set_milestone_done(board, mid, REVIEWER, False)
    assert store.set_milestone_done(board, mid, NEXT, False)["state"] == "ready"

    store.configure_milestone(board, mid, USER, reviewer=REVIEWER)
    store.submit_milestone(board, mid, OWNER, "Checked release")
    approved = store.review_milestone(board, mid, REVIEWER, True, "Verified", 1)
    with pytest.raises(BoardError, match="reopen"):
        store.set_milestone_done(board, mid, NEXT, False)
    assert store._milestone(board, mid) == approved
    assert store.milestone_history(board, mid)[0]["invalidated_at"] is None
    assert store.set_milestone_done(board, mid, REVIEWER, False)["state"] == "ready"
    store.submit_milestone(board, mid, OWNER, "Checked revision")
    store.review_milestone(board, mid, REVIEWER, True, "Verified", 2)
    assert store.set_milestone_done(board, mid, OWNER, False)["state"] == "ready"


def test_graph_validation_and_undo(store, board):
    other, _ = store.create_board("Other", "parser", "another")
    foreign = store.add_milestone(other.id, "Other board", USER)
    store.mark_left(board, NEXT)
    with pytest.raises(BoardError, match="string"):
        store.add_milestone(board, 123, USER)
    for invalid in ({"owner": NEXT}, {"owner": "missing"}, {"reviewer": REVIEWER},
                    {"owner": OWNER, "reviewer": "@mochi"}, {"depends_on": [foreign["id"]]}):
        with pytest.raises(BoardError):
            store.add_milestone(board, "invalid", USER, **invalid)
    assert not store.milestones(board) and not store.all_messages(board)
    root = store.add_milestone(board, "Plan", USER)["id"]
    mid = store.add_milestone(board, "Build", USER, owner=OWNER, depends_on=[root])["id"]
    end = store.add_milestone(board, "Check", USER, owner=REVIEWER, reviewer=USER, depends_on=[root, mid])["id"]
    for target in (root, end):
        with pytest.raises(BoardError, match="cycle"):
            store.configure_milestone(board, root, USER, depends_on=[target])
    with pytest.raises(BoardError, match="dependent"):
        store.delete_milestone(board, root)
    store.set_milestone_done(board, root, USER)
    assert store._milestone(board, end)["blocked_by"] == [mid]
    store.set_milestone_done(board, root, USER, False)
    assert not store.unread(board, OWNER, active_only=True)
    store.set_milestone_done(board, root, USER)
    with pytest.raises(BoardError, match="blocked"):
        store.submit_milestone(board, end, REVIEWER, "early")
    with pytest.raises(BoardError, match="owner"):
        store.set_milestone_done(board, mid, USER)
    store.set_milestone_done(board, mid, OWNER)
    store.submit_milestone(board, end, REVIEWER, "build passes")
    for dep in (root, mid):
        with pytest.raises(BoardError, match="dependent"):
            store.set_milestone_done(board, dep, USER, False)
    assert store.review_milestone(board, end, USER, True, "verified", 1)["state"] == "done"


def test_delivery_preserves_approval_visibility(store, board):
    for delivery in ("fyi", "update"):
        with pytest.raises(BoardError, match="approval"):
            store.post_to(board, OWNER, "@user proceed?", "approval", delivery=delivery)
    note = store.post_to(board, OWNER, "@user for reference", delivery="fyi")
    approval = store.post_to(board, OWNER, "@user proceed?", "approval")
    assert store.unread(board, USER, active_only=True) == [approval]
    assert store.unread(board, USER) == [note, approval]


def test_concurrent_decisions_release_only_once(store, board):
    mid = store.add_milestone(board, "Review", USER, owner=OWNER, reviewer=REVIEWER)["id"]
    store.add_milestone(board, "Release", USER, owner=NEXT, depends_on=[mid])
    store.submit_milestone(board, mid, OWNER, "Verified")
    barrier = Barrier(2)

    def decide(conn):
        barrier.wait(timeout=10)
        try:
            return conn.review_milestone(board, mid, REVIEWER, True, "OK", 1)["state"]
        except BoardError as error:
            assert "stale" in str(error)
            return "stale"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(decide, [store, Store(store.url)])) == ["done", "stale"]
    assert len([m for m in store.all_messages(board) if m.target == NEXT]) == 1


def test_upgrade_keeps_existing_messages_and_checkboxes(store, board):
    mid = store.add_milestone(board, "Original", USER)["id"]
    store.set_milestone_done(board, mid, OWNER)
    post = store.post_to(board, OWNER, "Done")
    store.db.execute("DROP TABLE milestone_reviews")
    for column in ("owner", "reviewer", "configured_by", "depends_on", "revision", "notice_id"):
        store.db.execute(f"ALTER TABLE milestones DROP COLUMN {column}")
    for column in ("target", "delivery"):
        store.db.execute(f"ALTER TABLE messages DROP COLUMN {column}")
    upgraded = Store(store.url)
    task = upgraded._milestone(board, mid)
    assert task["done_by"] == OWNER and task["state"] == "done" and task["depends_on"] == []
    assert upgraded.get_message(post.id) == post
