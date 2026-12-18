"""Read a discussion without consuming the inbox or resolving pending questions."""

import re

import anyio
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from test_mcp import _call, _params


def test_discussion_keeps_question_open_until_answered(store):
    board, key = store.create_board("Release", "parser", "user")
    q = store.post(key, "user", "Which export should we ship?", "question")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            instructions = (await s.initialize()).instructions
            assert "read_messages(thread=" in instructions and 'kind="answer", reply_to=' in instructions
            await _call(s, "join_board", key=key, nickname="fig")
            await _call(s, "post", thread=q.id, content="Checking the nightly build")
            comment = store.max_message_id(board.id)
            assert "Which export" in await _call(s, "read_messages", check_questions=True)
            assert (await _call(s, "post", thread=q.id, reply_to=q.id, content="Both")).startswith("error:")
            assert store.max_message_id(board.id) == comment
            await _call(s, "post", kind="answer", reply_to=q.id, content="Ship the signed archive")
            assert "Open requests:\n(none)" in await _call(s, "read_messages", check_questions=True)
            text = await _call(s, "read_messages", thread=comment)
            assert text.index("Which export") < text.index("Checking the nightly") < text.index("Ship the signed")
            assert f"fig/answer re #{q.id}" in text

            await _call(s, "task", action="add", text="Publish archive")
            mid = store.milestones(board.id)[0]["id"]
            await _call(s, "post", task=mid, content="Verifying checksum")
            root = store.max_message_id(board.id)
            await _call(s, "post", task=mid, content="Checksum matches")
            await _call(s, "post", content=f"Related to m{mid} but separate")
            assert f"thread #{root}" in await _call(s, "task", id=mid)
            text = await _call(s, "read_messages", thread=root)
            assert "Verifying checksum" in text and "Checksum matches" in text and "separate" not in text

    anyio.run(run)


def test_thread_pages_do_not_join_switch_boards_or_acknowledge_posts(store):
    board, key = store.create_board("Release", "parser", "user")
    other, other_key = store.create_board("Docs", "parser", "user")
    foreign = store.post(other_key, "user", "Docs only")
    root = store.post(key, "user", "Build log")
    replies = [store.post(key, "user", f"Build {n}", thread=root.id) for n in range(15)]

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await _call(s, "join_board", key=key, nickname="fig")
            store.post(key, "user", "@fig review patches")

            async def read(**args):
                return await _call(s, "read_messages", **args)

            assert "Docs only" in await read(key=other_key, thread=foreign.id)
            assert (await _call(s, "post", key=other_key, thread=root.id, content="Wrong board")).startswith("error:")
            assert not store.presence(other.id)
            for args in (dict(thread=foreign.id), dict(thread=0), dict(before=1), dict(thread=root.id, before=-1),
                         dict(thread=root.id, since_id=0), dict(thread=root.id, ids=[root.id])):
                assert (await read(**args)).startswith("error:")
            page = await read(thread=root.id)
            assert "review patches" not in page and "Build log" in page
            before = re.search(rf"read_messages\(thread={root.id}, before=(\d+)\)", page)
            older = await read(thread=root.id, before=int(before.group(1)))
            assert "Build log" in older and "before=" not in older
            assert re.findall(r"Build (\d+)", older + "\n" + page) == [str(n) for n in range(len(replies))]
            fresh = await read()
            assert "@you" in fresh and "review patches" in fresh and "Build log" not in fresh
            assert "nothing new" in await read()

    anyio.run(run)
