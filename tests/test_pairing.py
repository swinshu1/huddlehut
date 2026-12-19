"""Join local boards by name or use a one-time code on either database."""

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
        assert code not in payload and key not in payload and '"pairings"' not in payload
    with pytest.raises(HTTPError) as exc:
        send(f"{base}/api/boards/{board.id}/pair", {"code": code})
    assert exc.value.code == 404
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

        store.post(key, "user", f"@{store.nicknames(board.id)[agent]} Recheck the calendar", delivery="action")
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            inbox = await call(s, "read_messages", joiner)
            assert MARKER.search(inbox)[2] == agent and "Recheck the calendar" in inbox
            await call(s, "leave_board", joiner)
            assert "error:" in await call(s, "join_board", joiner, key=code, nickname="figgy")
            assert "error:" in await call(s, "read_messages", joiner)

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


def test_keyless_join_and_resume(store):
    owner, other = codex_meta("build"), codex_meta("review", parent="build")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()

            async def join(meta, **args):
                return await call(s, "join_board", meta, nickname="mochi", **args)

            assert (await join(owner)).startswith("error:")
            first, key = store.create_board("Report release", "reports", "user")
            assert (await call(s, "read_messages", owner)).startswith("error:")
            if store.db.kind == "postgres":
                for args in ({}, {"board": first.name}):
                    denied = await join(owner, **args)
                    assert denied.startswith("error:") and first.name not in denied and first.id not in denied
                assert not store.presence(first.id)
                joined = await join(owner, key=pairing.invite(store, first.id))
            else:
                joined = await join(owner)
            board_id, agent = MARKER.search(joined).groups()
            assert board_id == first.id and key not in joined
            second, _ = store.create_board("Another report", "reports", "user")
            ping = store.post(key, "user", "@mochi recheck the calendar", delivery="action")
            assert MARKER.search(await join(owner)).groups() == (first.id, agent)
            assert ping.content in await call(s, "read_messages", owner)
            assert ping.content not in await call(s, "read_messages", owner)
            if store.db.kind == "sqlite":
                for args in ({}, {"board": "Another"}, {"key": key, "board": second.name}):
                    assert (await join(other, **args)).startswith("error:")
                assert (await call(s, "read_messages", other)).startswith("error:")
                selected = MARKER.search(await join(other, board=second.name))
                assert selected[1] == second.id and selected[2] != agent
            store.close_board_by_id(first.id, "user")
            assert (await call(s, "read_messages", owner)).startswith("error:")
            assert (await join(owner)).startswith("error:")
            assert agent not in store.presence(second.id)
            if store.db.kind == "sqlite":
                switched = await join(owner, board=second.name)
            else:
                switched = await join(owner, key=pairing.invite(store, second.id))
            assert MARKER.search(switched).groups() == (second.id, agent)

    anyio.run(run)


def test_exact_name_requires_a_stable_session_and_one_open_match(tmp_path):
    store = Store(tmp_path / "board.db")
    client = "claude-code:session"
    agent = store.identity(client, "claude-code-1234")
    first, key = store.create_board("release", "reports", "user")
    for identity in (None, "claude-code:other"):
        with pytest.raises(BoardError):
            pairing.request(store, identity, agent, "acorn")
    grant = pairing.request(store, client, agent, "acorn")
    second, _ = store.create_board(first.name, "reports", "user")
    with pytest.raises(BoardError):
        pairing.request(store, client, agent, "acorn", first.name)
    assert pairing.current(store, client, agent) == grant
    store.close_board(key, "user")
    assert pairing.current(store, client, agent) is None
    assert pairing.request(store, client, agent, "acorn", first.name).board_id == second.id
