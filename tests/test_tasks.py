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


def test_owner_replaces_pending_submission_once(store, board):
    mid = store.add_milestone(board, "Check parser", USER, owner=OWNER, reviewer=REVIEWER)["id"]
    store.submit_milestone(board, mid, OWNER, "Initial fixture")
    original, = store.unread(board, REVIEWER, wake_only=True)
    with pytest.raises(BoardError, match="review pending.*revision"):
        store.submit_milestone(board, mid, OWNER, "Initial fixture")
    with pytest.raises(BoardError, match="owner"):
        store.submit_milestone(board, mid, REVIEWER, "Replace", revision=1)

    store.submit_milestone(board, mid, OWNER, "Corrected fixture", revision=1)
    with pytest.raises(BoardError, match="stale"):
        store.submit_milestone(board, mid, OWNER, "Late retry", revision=1)
    with pytest.raises(BoardError, match="stale"):
        store.review_milestone(board, mid, REVIEWER, True, "Checked original", 1)
    replacement, = store.unread(board, REVIEWER, wake_only=True)
    assert "r2" in replacement.content and store.get_message(original.id).delivery == "update"

    store.review_milestone(board, mid, REVIEWER, False, "Add Unicode", 2)
    with pytest.raises(BoardError, match="stale"):
        store.submit_milestone(board, mid, OWNER, "Late retry", revision=1)
    assert store.submit_milestone(board, mid, OWNER, "Added Unicode")["revision"] == 3
    first, second, third = store.milestone_history(board, mid)
    assert first["invalidated_at"] and first["submission"] == "Initial fixture" and first["approved"] is None
    assert second["submission"] == "Corrected fixture" and second["feedback"] == "Add Unicode"
    assert third["submission"] == "Added Unicode"


def test_coordinator_replaces_pending_owner_without_weakening_review(store, board):
    store.set_nickname(board, "backup", "birch")
    store.set_coordinators(board, [NEXT, OWNER])
    mid = store.add_milestone(board, "Check build", USER, owner=OWNER, reviewer=REVIEWER)["id"]
    pending = store.submit_milestone(board, mid, OWNER, "First build")
    review, = store.unread(board, REVIEWER, wake_only=True)
    with pytest.raises(BoardError, match="independent"):
        store.configure_milestone(board, mid, OWNER, reviewer="birch")
    with pytest.raises(BoardError, match="independent"):
        store.configure_milestone(board, mid, OWNER, owner="birch", reviewer=OWNER)
    with pytest.raises(BoardError):
        store.configure_milestone(board, mid, NEXT, reviewer="")
    assert store.configure_milestone(board, mid, NEXT, owner=OWNER) == pending

    reset = store.configure_milestone(board, mid, NEXT, owner="birch")
    assert reset["state"] == "ready" and reset["submission"] is None
    assert reset["owner"] == "backup" and reset["reviewer"] == REVIEWER
    assert reset["configured_by"] == USER
    assert store.get_message(review.id).delivery == "update"
    assignment, = store.unread(board, "backup", wake_only=True)
    assert assignment.target == "backup"
    with pytest.raises(BoardError, match="independent"):
        store.configure_milestone(board, mid, OWNER, reviewer=OWNER)
    with pytest.raises(BoardError, match="stale"):
        store.review_milestone(board, mid, REVIEWER, True, "First build passed", 1)
    with pytest.raises(BoardError, match="independent review"):
        store.set_milestone_done(board, mid, "backup")
    assert store.submit_milestone(board, mid, "backup", "Rebuilt")["revision"] == 2
    first, second = store.milestone_history(board, mid)
    assert first["invalidated_at"] and first["submitted_by"] == OWNER
    assert second["submitted_by"] == "backup" and second["reviewer"] == REVIEWER


def test_handoffs_are_scoped_to_each_appointment_and_departed_roles(store, board):
    store.set_nickname(board, "backup", "birch")
    mid = store.add_milestone(board, "Release", USER, owner=OWNER, reviewer=REVIEWER)["id"]
    with pytest.raises(BoardError):
        store.configure_milestone(board, mid, NEXT, owner="birch")
    store.set_coordinators(board, [NEXT, "backup"])
    store.end_session(board, OWNER)
    store.end_session(board, OWNER)
    store.end_session(board, REVIEWER)
    for agent in (NEXT, "backup"):
        appointment, *handoffs = store.unread(board, agent, wake_only=True)
        assert len(handoffs) == 2
        assert all(n.target == agent and n.reply_to == appointment.id and f"m{mid}" in n.content for n in handoffs)
    store.set_coordinators(board, [NEXT])
    assert not store.unread(board, "backup", wake_only=True)
    notices = store.unread(board, NEXT, wake_only=True)
    assert len(notices) == 3
    unrelated = store.post_to(board, USER, "Check the release notes", reply_to=notices[0].id,
                              delivery="action", target=NEXT)
    with pytest.raises(BoardError, match="together"):
        store.configure_milestone(board, mid, NEXT, reviewer=NEXT)
    with pytest.raises(BoardError, match="independent"):
        store.configure_milestone(board, mid, NEXT, owner=NEXT, reviewer="birch")
    task = store.configure_milestone(board, mid, NEXT, owner="birch", reviewer=NEXT)
    assert task["configured_by"] == USER and task["owner"] == "backup"
    with pytest.raises(BoardError):
        store.configure_milestone(board, mid, NEXT, reviewer="")
    store.end_session(board, NEXT)
    store.touch(board, NEXT)
    assert store.coordinators(board) == []
    assert store.unread(board, NEXT, wake_only=True) == [unrelated]
    owner_action, = store.unread(board, "backup", wake_only=True)
    store.set_coordinators(board, ["backup"])
    store.end_session(board, NEXT)
    store.set_coordinators(board, ["backup"])
    assert len(store.unread(board, "backup", wake_only=True)) == 3
    store.set_coordinators(board, [])
    assert store.unread(board, "backup", wake_only=True) == [owner_action]
    assert store.coordinators(board) == []


def test_reusing_a_name_cannot_inherit_another_boards_goals_or_coordinator(store, board):
    other, key = store.create_board("Another board", "release", USER)
    for agent, name in ((OWNER, "mochi"), (NEXT, "pebble")):
        store.set_nickname(other.id, agent, name)
        store.end_session(board, agent)
    store.set_coordinators(other.id, [NEXT])
    store.agent_goal(other.id, NEXT, "mochi", "Check release", None)
    store.close_board(key, USER)
    for name in ("pebble", "mochi"):
        assert store.dormant_holder(board, name, "codex") is None
    store.reopen_board(key, USER)
    assert store.coordinators(other.id) == [NEXT]
    assert store.presence(other.id)[OWNER]["objective"] == "Check release"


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
