"""Invite or confirm a particular session through the viewer without sending a board key."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.error import HTTPError

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from huddlehut import pairing
from huddlehut.store import MAX_POST_CHARS, BoardError, Store, hash_key
from test_conversations import MARKER, call, codex_meta
from test_goal import board_json, send, served  # noqa: F401
from test_mcp import _params


def test_invite_joins_one_conversation_without_inheriting_a_departed_review(served):
    store, base = served
    board, key = store.create_board("Report release", "reports", "user")
    store.set_nickname(board.id, "codex-aaaa", "fig")
    store.set_nickname(board.id, "codex-bbbb", "mochi")
    mid = store.add_milestone(board.id, "Check export", "user", owner="fig", reviewer="mochi")["id"]
    store.submit_milestone(board.id, mid, "codex-aaaa", "Export ready")
    store.end_session(board.id, "codex-bbbb")
    url = f"{base}/api/boards/{board.id}/invite"
    with pytest.raises(HTTPError) as exc:
        send(url, {}, headers={})
    assert exc.value.code == 403
    invite = send(url, {})
    code = invite["code"]
    assert set(invite) == {"code"} and code.startswith("hut_") and key not in code
    saved, = store._all("SELECT * FROM board_invites WHERE board_id=?", (board.id,))
    assert saved["code_hash"] == hash_key(code) and code not in dict(saved).values()
    for suffix in ("", "?pair=1"):
        payload = json.dumps(board_json(base, board.id + suffix))
        assert code not in payload and key not in payload
    with pytest.raises(BoardError):
        store.board_for_key(code)

    agent = store.identity("codex:joiner", "codex-cccc")
    other = store.identity("codex:other", "codex-dddd")
    joiner, rejected = codex_meta("joiner"), codex_meta("other")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()

            async def reject(nickname, status="unexpected"):
                result = await call(s, "join_board", rejected, key=code, nickname=nickname, status=status)
                assert result.startswith("error:") and code not in result and board.name not in result
                assert "error:" in await call(s, "read_messages", rejected)
                assert pairing.current(store, "codex:other", other) is None
                assert other not in store.presence(board.id) and store.get_cursor(board.id, other) is None
                assert not any(m.author == other for m in store.all_messages(board.id))

            await reject("two words")
            await reject("acorn", "   ")
            await reject("acorn", "x" * (MAX_POST_CHARS + 1))
            joined = await call(s, "join_board", joiner, key=code, nickname="mochi")
            assert MARKER.search(joined).groups() == (board.id, agent)
            assert code not in joined and key not in joined and store.nicknames(board.id)[agent] != "mochi"
            result = await call(s, "task", joiner, action="approve", id=mid, revision=1, evidence="Checked")
            assert "independent reviewer" in result
            await reject("acorn")

        store.post(key, "user", "Recheck the calendar")
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            inbox = await call(s, "read_messages", joiner)
            assert MARKER.search(inbox)[2] == agent and "Recheck the calendar" in inbox
            await call(s, "leave_board", joiner)
            assert "error:" in await call(s, "join_board", joiner, key=code, nickname="figgy")

    anyio.run(run)


def test_invite_survives_restart_and_only_one_concurrent_join_wins(served, monkeypatch):
    store, base = served
    board, key = store.create_board("Release", "reports", "user")
    url = f"{base}/api/boards/{board.id}/invite"
    code = send(url, {})["code"]
    agents = {client: store.identity(client, agent) for client, agent in
              (("codex:one", "codex-1111"), ("codex:two", "codex-2222"))}
    barrier = Barrier(2)

    def redeem(client):
        conn = Store(store.url)
        barrier.wait(timeout=10)
        try:
            return pairing.redeem(conn, code, client, agents[client], "acorn")
        except BoardError:
            return None

    future = time.time() + 365 * 86400
    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(time, "time", lambda: future)
        winner, = filter(None, pool.map(redeem, agents))
    assert store.board_for_key(winner).id == board.id
    assert winner == pairing.current(store, winner.client, winner.agent)
    loser, = agents.keys() - {winner.client}
    assert pairing.current(store, loser, agents[loser]) is None
    assert store.get_cursor(board.id, agents[loser]) is None and agents[loser] not in store.presence(board.id)

    unused = send(url, {})["code"]
    store.close_board(key, "user")
    with pytest.raises(HTTPError):
        send(url, {})
    store.reopen_board(key, "user")
    with pytest.raises(BoardError):
        pairing.redeem(store, unused, loser, agents[loser], "fig")
    with pytest.raises(BoardError):
        store.board_for_key(winner)


def test_pair_and_resume_a_specific_conversation(served):
    store, base = served
    b, key = store.create_board("Report release", "reports", "user")
    url = f"{base}/api/boards/{b.id}/pair"
    store.set_nickname(b.id, "codex-ffff", "mochi")
    store.set_coordinators(b.id, ["codex-ffff"])
    store.end_session(b.id, "codex-ffff")
    owner, other = codex_meta("build"), codex_meta("review", parent="build")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            request = await call(s, "join_board", owner, nickname="mochi")
            assert request.startswith("Pairing ") and b.name not in request and b.id not in request
            assert request == await call(s, "join_board", owner, nickname="mochi")
            code = request.split()[1]
            assert "error:" in await call(s, "post", owner, content="too early")
            assert "error:" in await call(s, "join_board", other, key=code, nickname="mochi")
            assert code not in await call(s, "join_board", other, nickname="mochi")
            assert board_json(base, b.id)["pairings"] == []
            pending = board_json(base, b.id + "?pair=1")["pairings"]
            assert {"code": code, "nickname": "mochi", "tool": "codex"} in pending
            for i in range(21):
                store.post(key, "lead", f"Routine update {i}", "status")
            assert send(url, {"code": code})["ok"]
            # The approved session may take a while to retry. The compact join is only a preview.
            ping = store.post(key, "lead", "@all pause release until review", delivery="action")
            with pytest.raises(HTTPError):
                send(url, {"code": code})
            assert "error:" in await call(s, "read_messages", other)
            joined = await call(s, "join_board", owner, nickname="mochi")
            agent = MARKER.search(joined)[2]
            assert key not in joined and b.name in joined
            assert agent not in store.coordinators(b.id) and store.nicknames(b.id)[agent] != "mochi"
            inbox = await call(s, "read_messages", owner)
            assert f"@you #{ping.id}" in inbox and ping.content in inbox and "Routine update" not in inbox
            assert ping.content not in await call(s, "read_messages", owner)
            assert "ok #" in await call(s, "post", owner, content="ready")

        store.post(key, "user", "Recheck the calendar")
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            inbox = await call(s, "read_messages", owner)
            assert MARKER.search(inbox)[2] == agent and "Recheck the calendar" in inbox
            assert "Recheck the calendar" not in await call(s, "read_messages", owner)
            await call(s, "leave_board", owner)
            later = store.post(key, "lead", "@all check the new release date", delivery="action")
            again = await call(s, "join_board", owner, nickname="mochi")
            assert again.startswith("Pairing ")
            assert send(url, {"code": again.split()[1]})["ok"]
            await call(s, "join_board", owner, nickname="mochi")
            assert later.content in await call(s, "read_messages", owner)

    anyio.run(run)


def test_expiry_and_competing_approvals(store):
    client = "claude-code:session"
    agent = store.identity(client, "claude-code-1234")
    boards = [store.create_board(n, "release", "user")[0].id for n in ("alpha", "beta")]
    first = pairing.request(store, client, agent, "acorn").split()[1]
    store.db.execute("UPDATE pairings SET expires_at=0")
    assert not pairing.pending(store)
    with pytest.raises(BoardError):
        pairing.approve(store, boards[0], first)
    code = pairing.request(store, client, agent, "acorn").split()[1]

    def approve(board):
        try:
            pairing.approve(Store(store.url), board, code)
            return board
        except BoardError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = list(filter(None, pool.map(approve, boards)))
    grant = pairing.current(store, client, agent)
    assert winners == [store.board_for_key(grant).id]
    store.end_session(grant.board_id, agent)
    with pytest.raises(BoardError):
        store.board_for_key(grant)

    code = pairing.request(store, client, agent, "oak").split()[1]
    pairing.approve(store, boards[0], code)
    store.close_board_by_id(boards[0], "user")
    assert pairing.current(store, client, agent) is None
    assert pairing.request(store, client, agent, "pine").startswith("Pairing ")
