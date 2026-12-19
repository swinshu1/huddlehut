"""A worker can inspect unrelated updates without disturbing the live inbox."""

import anyio
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from huddlehut.compact import render_inbox, take_inbox
from test_conversations import call, codex_meta
from test_mcp import _params


def test_lookups_preserve_live_delivery(store):
    b, key = store.create_board("Release", "parser", "user")
    _, other = store.create_board("Separate", "parser", "user")
    foreign = store.post(other, "user", "unrelated")
    store.set_nickname(b.id, "codex-1111", "apple")
    store.set_nickname(b.id, "codex-2222", "pear")
    actor = codex_meta("T-worker")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            await call(session, "join_board", actor, key=key, nickname="fig")
            body = "Dashboard progress. " * 20 + "Final chart attached."
            report = store.post(key, "codex-1111", body, "status")
            chunk = await call(session, "post", actor, content="Started parser")
            assert "Dashboard" not in chunk and "Final chart" not in chunk
            store.post(key, "user", "@fig apply the revised parser contract")

            async def read(**args):
                return await call(session, "read_messages", actor, **args)

            assert body in await read(ids=[report.id])
            assert "error:" in await read(ids=[foreign.id])
            assert "error:" in await read(ids=[report.id], since_id=0)
            assert body in await read(since_id=0)
            await read(since_id=99999)
            fresh = await read()
            assert "@you" in fresh and "revised parser" in fresh and "Dashboard" not in fresh
            assert "nothing new" in await read()
            private = store.post(key, "codex-1111", "@pear unrelated summary", delivery="fyi")
            store.post(key, "codex-2222", "@fig take over", reply_to=private.id)
            reply = await read()
            assert "take over" in reply and "unrelated summary" not in reply
            assert "unrelated summary" in await read(since_id=private.id)

    anyio.run(run)


def test_protected_updates_remain_whole_for_workers_and_coordinators(store):
    b, key = store.create_board("Release", "parser", "user")
    for who in ("lead", "backup", "build", "check", "ship", "other"):
        store.set_nickname(b.id, who, who)
    store.set_coordinators(b.id, ["lead", "backup"])
    mid = store.add_milestone(b.id, "Build", "lead", owner="build", reviewer="check")["id"]
    store.add_milestone(b.id, "Deploy", "lead", owner="ship", depends_on=[mid])
    detail = "Revised artifact. " * 15 + "Keep previous export."
    store.post(key, "build", f"@lead @backup @check @ship m{mid} {detail}", "result")
    for who in ("lead", "backup", "check", "ship"):
        batch, more = take_inbox(store, b.id, who, 10, 4000)
        assert not more and detail in render_inbox(store, who, batch)
    assert take_inbox(store, b.id, "other", 10, 4000) == ([], False)
    q = store.post(key, "other", "Which export?", "question")
    store.post(key, "build", detail, "answer", reply_to=q.id)
    store.post(key, "build", "@other " + detail, "status")
    batch, more = take_inbox(store, b.id, "other", 10, 4000)
    text = render_inbox(store, "other", batch)
    assert not more and text.count(detail) == 2 and text.count("@you") == 1
