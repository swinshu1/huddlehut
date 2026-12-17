"""Confirm a particular session through the viewer without sending a board key."""

from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from huddlehut import pairing
from huddlehut.store import BoardError, Store
from test_conversations import MARKER, call, codex_meta
from test_goal import board_json, send, served  # noqa: F401
from test_mcp import _params


def test_pair_and_resume_a_specific_conversation(served):
    store, base = served
    b, key = store.create_board("Report release", "reports", "user")
    url = f"{base}/api/boards/{b.id}/pair"
    store.set_nickname(b.id, "codex-ffff", "mochi")
    store.set_approvers(b.id, ["mochi"])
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
            assert agent not in store.approvers(b.id) and store.nicknames(b.id)[agent] != "mochi"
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
