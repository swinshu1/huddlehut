"""Whether a message can reach an agent and whether it's answering, so nobody waits on one that can't."""

import re
import time

import anyio
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from huddlehut.reach import STUCK_AFTER, reach
from huddlehut.store import SESSION_TIMEOUT, Store
from huddlehut.viewer import Viewer
from test_mcp import _call, _params


def _age(store, table, column, where, args, seconds):
    store.db.execute(f"UPDATE {table} SET {column} = ? WHERE {where}", (time.time() - seconds, *args))


def test_each_agent_is_working_idle_unlinked_or_not_responding(store):
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    agents = {"claude-code-aaaa": "mochi", "codex-bbbb": "otter", "claude-code-cccc": "pebble", "codex-dddd": "sprout"}
    for agent, nick in agents.items():
        store.set_nickname(board.id, agent, nick)
    for agent in ("codex-bbbb", "claude-code-cccc"):
        store.touch(board.id, agent, cwd="/work")                     # hooks linked: a working folder is known
    for agent in ("codex-bbbb", "claude-code-cccc", "codex-dddd"):
        _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, agent), 3600)

    asked = store.post(key, "claude-code-aaaa", "@pebble which accounts did you make?", "question")
    _age(store, "messages", "created_at", "id = ?", (asked.id,), STUCK_AFTER + 60)
    store.post(key, "claude-code-aaaa", "@otter logins next", "note")   # fresh: not stuck yet

    r = reach(store, board.id)
    assert {a: r[a]["status"] for a in r} == {
        "claude-code-aaaa": "working", "codex-bbbb": "idle", "claude-code-cccc": "not responding", "codex-dddd": "unlinked"}
    assert (r["claude-code-cccc"]["waiting"], r["codex-bbbb"]["waiting"]) == (1, 1)
    roster = Viewer(store).board(board.id)["agents"]
    assert roster["codex-dddd"]["availability"] == "idle"  # unlinked
    assert roster["codex-bbbb"]["availability"] == "idle"  # ping in flight
    assert roster["claude-code-cccc"]["availability"] == "not responding"
    _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, "claude-code-cccc"), STUCK_AFTER + 90)
    assert Viewer(store).board(board.id)["agents"]["claude-code-cccc"]["availability"] == "not responding"

    store.touch(board.id, "claude-code-cccc", cwd="/work")            # it acted again: answering
    assert reach(store, board.id)["claude-code-cccc"]["status"] == "working"
    _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, "claude-code-cccc"), SESSION_TIMEOUT + 1)
    assert Viewer(store).board(board.id)["agents"]["claude-code-cccc"]["availability"] == "idle"
    store.mark_left(board.id, "codex-dddd")
    assert "codex-dddd" not in reach(store, board.id)


def test_a_ping_the_wake_service_delivered_still_counts_until_the_agent_acts(store):
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    store.set_nickname(board.id, "codex-bbbb", "otter")
    store.touch(board.id, "codex-bbbb", cwd="/work")
    _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, "codex-bbbb"), 3600)
    old = store.post(key, "claude-code-aaaa", "@otter rerun the gate?", "question")
    _age(store, "messages", "created_at", "id = ?", (old.id,), STUCK_AFTER + 60)
    store.record_wake_delivery(board.id, "codex-bbbb", [old.id])      # queued to its thread, never answered
    r = reach(store, board.id)["codex-bbbb"]
    assert (r["status"], r["waiting"]) == ("not responding", 1)

    store.touch(board.id, "codex-bbbb", cwd="/work")                  # it answered: the old ping no longer counts
    new = store.post(key, "claude-code-aaaa", "@otter and the cleanup?", "question")
    _age(store, "messages", "created_at", "id = ?", (new.id,), STUCK_AFTER + 30)
    _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, "codex-bbbb"), STUCK_AFTER + 60)
    r = reach(store, board.id)["codex-bbbb"]
    assert (r["status"], r["waiting"]) == ("not responding", 1)       # the new one, not hidden by the old


def test_the_viewer_shows_reach_on_each_agent(store):
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    store.set_nickname(board.id, "claude-code-aaaa", "mochi")
    store.set_nickname(board.id, "codex-dddd", "sprout")
    _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, "codex-dddd"), 3600)
    agents = Viewer(store).board(board.id)["agents"]
    assert agents["codex-dddd"]["reach"]["status"] == "unlinked"
    assert agents["claude-code-aaaa"]["reach"]["status"] == "working"


def test_naming_an_agent_that_cant_answer_says_so(db_url):
    store = Store(db_url)
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    store.set_nickname(board.id, "codex-dddd", "sprout")                # its hooks never linked
    store.set_nickname(board.id, "claude-code-cccc", "pebble")
    store.touch(board.id, "claude-code-cccc", cwd="/work")
    for agent in ("codex-dddd", "claude-code-cccc"):
        _age(store, "presence", "seen_at", "board_id = ? AND agent = ?", (board.id, agent), 3600)
    old = store.post(key, "claude-code-aaaa", "@pebble status?", "question")
    _age(store, "messages", "created_at", "id = ?", (old.id,), STUCK_AFTER + 60)

    async def run():
        async with stdio_client(_params(db_url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await _call(s, "join_board", key=key, nickname="otter")
            both = await _call(s, "post", content="@sprout @pebble harness ready", kind="note")
            everyone = await _call(s, "post", content="@all harness ready", kind="note")
            passing = await _call(s, "post", content="sprout's report helped", kind="note")
            return both, everyone, passing

    both, everyone, passing = anyio.run(run)
    assert "sprout's hooks aren't linked, so nothing wakes it" in both
    assert re.search(r"pebble hasn't acted on the board for \d+m and 2 message\(s\) wait for it", both)
    assert "hooks aren't linked" not in everyone and "hasn't acted" not in everyone   # @all waits on no one
    assert "hooks aren't linked" not in passing                                     # a name in passing


def test_old_board_code_is_flagged(db_url):
    """A board server keeps the code it started with. Servers record their feature level as they act;
    one that recorded none (or a lower one) runs old code, and restarting its session updates it."""
    from huddlehut.store import SERVER_LEVEL

    store = Store(db_url)
    board, key = store.create_board("b", "p", "claude-code-aaaa")
    store.set_nickname(board.id, "codex-af18", "otter")                 # a server from before levels existed

    async def run():
        async with stdio_client(_params(db_url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            joined = await _call(s, "join_board", key=key, nickname="acorn")
            return re.search(r"you=([\w.-]+)\]", joined).group(1)

    me = anyio.run(run)
    assert store.presence(board.id)[me]["level"] == SERVER_LEVEL
    store.touch(board.id, me, cwd="/work")                              # hooks touch without a level: kept
    assert store.presence(board.id)[me]["level"] == SERVER_LEVEL
    r = reach(store, board.id)
    assert r[me]["current"] is True and r["codex-af18"]["current"] is False
