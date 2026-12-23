"""Host and guest journeys on temporary boards with SQLite and Postgres."""

import json
import uuid

import pytest

from huddlehut import online, pairing
from huddlehut.mentions import wake_recipients
from huddlehut.store import USER, Store


def join(access, invite, nickname="ash"):
    return access.action({"action": "join", "code": invite["code"], "nickname": nickname})


def act(access, guest, action="read", **fields):
    return access.action({"action": action, "boardId": guest["board"]["id"], **fields}, guest["token"])


def test_invite_join_read_and_leave(store):
    board, key = store.create_board("Launch", "/private/work", USER, "Ship in May")
    other, other_key = store.create_board("Unrelated", "internal", USER)
    store.post(other_key, USER, "Do not share")
    store.set_user_name("may")
    store.set_nickname(board.id, "codex-a5dc", "juniper")
    store.touch(board.id, "codex-a5dc", cwd="/private/work", toplevel="/private/repo", branch="draft")
    root = store.post(key, USER, "Hello?")
    answer = store.post(key, "codex-a5dc", "Hello", kind="answer", reply_to=root.id)
    access = online.GuestAccess(store)
    invite = access.invite(board.id)
    assert access.status(board.id) == {"members": [], "invites": [{"id": invite["id"], "expiresAt": invite["expiresAt"]}]}
    assert access.status(other.id) == {"members": [], "invites": []}
    for nick in ("owner", "may", "JUNIPER", "alex\nadmin"):
        with pytest.raises(online.GuestError):
            join(access, invite, nick)
    guest = join(access, invite)
    assert uuid.UUID(guest["board"]["id"]).version == 4
    with pytest.raises(online.GuestError) as used:
        join(access, invite, "willow")
    assert used.value.status == 410
    page = act(access, guest)
    assert page["board"] == guest["board"] == {"id": guest["board"]["id"], "name": "Launch",
                                                "createdAt": round(board.created_at * 1000),
                                                "closed": False, "goal": "Ship in May"}
    assert page["members"] == [{"id": "owner", "nickname": "may", "role": "owner"}, page["me"]]
    assert access.status(board.id) == {"members": [{**page["me"], "wakeEnabled": False}], "invites": []}
    assert page["invites"] == [] and not page["more"]
    assert page["messages"] == [
        {"id": root.id, "author": "may", "content": "Hello?", "kind": "note",
         "createdAt": round(root.created_at * 1000), "replyTo": None},
        {"id": answer.id, "author": "juniper · local", "content": "Hello", "kind": "answer",
         "createdAt": round(answer.created_at * 1000), "replyTo": root.id},
    ]
    assert not any(private in json.dumps(page) for private in (board.id, key, board.project, guest["token"], "codex-a5dc"))
    assert act(access, guest, "leave") == {"ok": True}
    with pytest.raises(online.GuestError):
        act(access, guest)


def test_revocation_scope_restart_and_expiry(store, monkeypatch):
    board, key = store.create_board("First", "repo", USER)
    other, _ = store.create_board("Second", "repo", USER)
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    second = join(access, access.invite(other.id))
    pending = access.invite(board.id)
    cancelled = access.invite(board.id)
    access.revoke(board.id, cancelled["id"])
    with pytest.raises(online.GuestError):
        join(access, cancelled)
    with pytest.raises(online.GuestError):
        act(access, guest, boardId=second["board"]["id"])
    with pytest.raises(online.GuestError):
        act(online.GuestAccess(Store(store.url)), guest)
    with pytest.raises(online.GuestError):
        join(online.GuestAccess(Store(store.url)), pending)
    access.revoke(board.id, act(access, guest)["me"]["id"])
    with pytest.raises(online.GuestError):
        act(access, guest)
    visitor = join(access, access.invite(board.id), "willow")
    access.stop(board.id)
    with pytest.raises(online.GuestError):
        act(access, visitor, "post", content="Disconnected")
    with pytest.raises(online.GuestError):
        join(access, pending)
    renewed = join(access, access.invite(board.id))
    assert guest["board"]["id"] != renewed["board"]["id"]
    assert act(access, second)["board"]["name"] == "Second"
    invite = access.invite(board.id)
    monkeypatch.setattr(online.time, "time", lambda: invite["expiresAt"] / 1000 + 1)
    with pytest.raises(online.GuestError):
        join(access, invite, "leaf")
    assert access.status(board.id)["invites"] == []
    store.close_board(key, USER)
    with pytest.raises(online.GuestError):
        act(access, renewed)
    assert access.status(board.id) == {"members": [], "invites": []}


def test_private_threads_and_join_secrets_stay_local(store):
    board, key = store.create_board("Huddle", "repo", USER)
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    pending = access.invite(board.id)
    store.set_goal(board.id, "Discuss " + key)
    pair = pairing.invite(store, board.id)
    ticket = store.issue_ticket(board.id, "sparrow")
    hidden = store.post(key, "sparrow", "Direct", delivery="action", target=USER)
    store.post(key, USER, "Private discussion", thread=hidden.id)
    store.post(key, "huddlehut", "Internal")
    approval = store.post(key, "sparrow", "Can I release?", "approval")
    store.decide(board.id, approval.id, False, "Private reasoning")
    store.post(key, USER, "Private followup", thread=approval.id)
    visible = store.post(key, USER, f"Check {key} {ticket} {pair} {guest['token']} {pending['code']} /Users/test/home")
    nested = store.post(key, "sparrow", "New request", "approval", thread=visible.id)
    comment = store.post(key, USER, "Private branch", thread=nested.id)
    store.post(key, "sparrow", "Also private", thread=comment.id)
    page = act(access, guest)
    assert [m["id"] for m in page["messages"]] == [visible.id]
    assert page["messages"][0]["content"].startswith("Check [redacted]")
    assert not any(s in json.dumps(page) for s in (guest["token"], pending["code"], key, ticket, pair, "/Users/test", board.id))
    for parent in (approval, hidden, nested, comment):
        with pytest.raises(online.GuestError):
            act(access, guest, "post", content="Reply", replyTo=parent.id)


def test_both_directions_preserve_nested_replies_without_resolving(store):
    board, key = store.create_board("Planning", "repo", USER)
    question = store.post(key, USER, "Ready?", "question")
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    visitor = join(access, access.invite(board.id), "leaf")
    msg = act(access, guest, "post", kind="answer", content="@all Yes", replyTo=question.id)["message"]
    another = act(access, visitor, "post", kind="status", content="own src/parser.py", replyTo=msg["id"])["message"]
    first, second = store.thread(board.id, question.id)["replies"]
    assert first.author == "online[ash]" and second.author == "online[leaf]"
    assert first.kind == second.kind == "note"
    assert second.parent_id == first.id and second.thread_id == question.id
    assert first.reply_to is second.reply_to is None
    assert not wake_recipients(first) and not wake_recipients(second)
    assert store.open_items(board.id) == [question]
    assert not store.claims(board.id)
    reply = store.post(key, USER, "Thanks!", thread=second.id)
    messages = act(access, guest, after=question.id)["messages"]
    assert messages[:2] == [msg, another]
    assert [m["replyTo"] for m in messages] == [question.id, first.id, second.id]
    assert act(access, guest, after=reply.id)["messages"] == []


def test_ordered_pages_and_disallowed_actions(store):
    board, key = store.create_board("Release", "repo", USER)
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    other, other_key = store.create_board("Other", "repo", USER)
    foreign = store.post(other_key, USER, "Elsewhere")
    posts = [store.post(key, USER, f"Update {i}") for i in range(104)]
    first = act(access, guest, after=0)
    last = act(access, guest)
    assert first["more"] and last["more"]
    assert [m["id"] for m in first["messages"]] == [p.id for p in posts[:100]]
    assert [m["id"] for m in last["messages"]] == [p.id for p in posts[4:]]
    rest = act(access, guest, after=first["messages"][-1]["id"])
    assert not rest["more"] and rest["messages"] == last["messages"][-4:]
    for action in ("list", "close", "create", "invite", "revoke", "approve"):
        with pytest.raises(online.GuestError):
            act(access, guest, action)
    for bad in ({"replyTo": foreign.id}, {"replyTo": True}, {"kind": "approval"}, {"delivery": "action"},
                {"content": ""}, {"content": "a" * 1001}, {"author": "user"}):
        with pytest.raises(online.GuestError):
            act(access, guest, "post", **{"content": "Bad", **bad})
    assert store.max_message_id(board.id) == posts[-1].id


def test_guest_post_rate_limit(store):
    board, _ = store.create_board("Release", "repo", USER)
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    for i in range(20):
        act(access, guest, "post", content=f"Update {i}")
    with pytest.raises(online.GuestError) as busy:
        act(access, guest, "post", content="Too fast")
    assert busy.value.status == 429


def test_guest_coordinator_is_scoped_to_one_membership(store):
    board, key = store.create_board("Review", "project", USER)
    other, other_key = store.create_board("Elsewhere", "other", USER)
    store.set_nickname(board.id, "codex-1234", "pear")
    access = online.GuestAccess(store)
    guest = join(access, access.invite(board.id))
    member_id = act(access, guest)["me"]["id"]
    visitor = join(access, access.invite(board.id), "fern")
    foreign = store.post(other_key, "fig", "Another board", "approval")
    private = store.post(key, "codex-1234", "For the owner", "approval", target=USER, delivery="action")
    nested = store.post(key, "codex-1234", "Nested private", "approval", thread=private.id)
    request = store.post(key, "codex-1234", "Ship docs?", "approval")
    store.add_milestone(board.id, "Draft /Users/owner/private.md", USER)
    for action in ("promote", "demote", "wake"):
        with pytest.raises(online.GuestError):
            act(access, visitor, action, id=member_id)
    with pytest.raises(online.GuestError):
        access.manage(other.id, "promote", member_id)
    access.manage(board.id, "promote", member_id)
    page = act(access, guest)
    assert page["me"]["role"] == "coordinator"
    assert {"pear", "ash", "fern", "all"} <= set(page["mentionNames"])
    assert "pear" not in act(access, visitor)["mentionNames"]
    assert [r["id"] for r in page["approvals"]] == [request.id]
    assert page["tasks"][0]["text"] == "Draft [redacted]"
    assert not any(text in json.dumps(page) for text in (private.content, nested.content, foreign.content, "codex-1234"))
    assert "approvals" not in act(access, visitor)
    for hidden in (private, nested, foreign):
        with pytest.raises(online.GuestError):
            act(access, guest, "decide", id=hidden.id, approved=True)
        assert store.get_message(hidden.id).answered_by is None
    result = act(access, guest, "decide", id=request.id, approved=True, note="Docs only")
    decision = store.get_message(result["id"])
    assert decision.author == "online[ash]" and decision.target == "codex-1234"
    assert store.get_message(request.id).approval_status == "approved"
    assert "Docs only" not in json.dumps(act(access, visitor))
    assert not store.coordinators(board.id)
    access.revoke(board.id, member_id)
    replacement = join(access, access.invite(board.id))
    assert act(access, replacement)["me"]["role"] == "guest"
    for stale in (guest, replacement):
        with pytest.raises(online.GuestError):
            act(access, stale, "coordination")


def test_guest_wake_peek_read_and_mentions_are_isolated(store):
    board, key = store.create_board("Planning", "docs", USER)
    store.post(key, USER, "@ash before join")
    access = online.GuestAccess(store)
    ash = join(access, access.invite(board.id))
    fern = join(access, access.invite(board.id), "fern")
    ash_id = act(access, ash)["me"]["id"]
    store.post(key, USER, "@ash private", delivery="action", target=USER)
    store.post(key, USER, "@ash update", delivery="update")
    store.post(key, USER, "Code `@ash`")
    act(access, fern, "post", content="@all update")
    assert act(access, ash, "wake") == {"pending": 0}
    act(access, fern, "post", content="@ASH can you check this?")
    number = act(access, ash, "wake")["pending"]
    assert number > 0 and act(access, ash, "wake")["pending"] == number
    assert act(access, fern, "wake")["pending"] == 0
    assert act(access, ash, after=0, ack=False)["wakeId"] == number
    assert act(access, ash)["wakeId"] == number
    assert act(access, ash, "wake")["pending"] == 0
    access.manage(board.id, "wake", ash_id)
    assert act(access, ash)["wakeId"] > number
    access.manage(board.id, "promote", ash_id)
    act(access, ash)
    store.post(key, "fig", "Approve draft?", "approval")
    assert act(access, ash, "wake")["pending"] > number
    assert act(access, fern, "wake")["pending"] == 0
    access.manage(board.id, "demote", ash_id)
    assert "approvals" not in act(access, ash)
    store.post(key, "fig", "Another draft?", "approval")
    assert act(access, ash, "wake")["pending"] == 0
