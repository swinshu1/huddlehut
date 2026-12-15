"""Every agent stays in the loop: huddlers on join, @you flags, unknown-mention feedback, hooks-off nudge."""

import re

import anyio
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from test_mcp import _params as mcp_params


def _params(db, agent):
    return mcp_params(db, agent, HUDDLEHUT_HOOK_GRACE="0")


async def _call(session, tool, **args):
    return (await session.call_tool(tool, args)).content[0].text


def test_agents_stay_in_the_loop(db_url):
    async def run():
        async with stdio_client(_params(db_url, "claude-code")) as (r1, w1), ClientSession(r1, w1) as claude, \
                   stdio_client(_params(db_url, "codex")) as (r2, w2), ClientSession(r2, w2) as codex:
            await claude.initialize()
            await codex.initialize()
            created = await _call(claude, "create_board", name="b", project="p", nickname="mochi")
            key = re.search(r"brd_\S+", created).group(0)
            joined = await _call(codex, "join_board", key=key, nickname="acorn", model="gpt-5-codex")
            assert re.search(r"Huddlers: acorn \(gpt-5-codex\), mochi", joined)          # who you can tag

            res = await _call(claude, "post", content="@acorn rerun the check pls; cc @pebble", kind="question")
            assert "@pebble isn't on this board, so they won't see it. Huddlers here: acorn, mochi." in res

            # codex: the mention is flagged; hooks never ran in this test, so it's told once to poll
            got = await _call(codex, "read_messages")
            assert re.search(r"^@you #\d+ mochi/question: @acorn rerun", got, re.M)
            assert "no hook delivery here" in got
            again = await _call(codex, "post", content="on it", kind="answer", reply_to=2)
            assert "no hook delivery" not in again                                        # once per board

            await _call(claude, "post", content="## Fixture status\n\n- Ready", kind="result")
            await _call(claude, "post", content="@acorn review the list:\n\n- Check spans", kind="note")
            await _call(claude, "post", content="@acorn run the check?", kind="question")
            got = await _call(codex, "read_messages")
            assert re.search(r"^#\d+ mochi/result: ## Fixture status\n\n- Ready$", got, re.M)
            assert re.search(r"^@you #\d+ mochi: @acorn review the list:\n\n- Check spans$", got, re.M)
            assert re.search(r"^@you #\d+ mochi/question: @acorn run the check\?$", got, re.M)

    anyio.run(run)
