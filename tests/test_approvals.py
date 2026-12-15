import json, re, threading, urllib.error, urllib.request  # noqa: E401
from http.server import ThreadingHTTPServer

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from huddlehut import cli, wake_service
from huddlehut.mentions import needs
from huddlehut.store import USER, BoardError, Store
from huddlehut.viewer import Viewer, make_handler
from test_mcp import _call, _params


@pytest.fixture
def board(store, monkeypatch):
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    b, key = store.create_board("b", "p", "codex-aaaa")
    for agent, nick in (("codex-aaaa", "pika"), ("codex-bbbb", "button3"), ("codex-cccc", "acorn4")):
        store.set_nickname(b.id, agent, nick)
    return b, key, store.post(key, "codex-aaaa", "Run S9m on Connect?", "approval")


def verdicts(store, b, ask):
    return [m.content for m in store.all_messages(b.id) if m.kind == "decision" and m.reply_to == ask.id]


def test_who_can_decide(store, board):
    b, key, ask = board
    store.post(key, "codex-bbbb", "APPROVED, she said go in chat", "decision", ask.id)   # a relay
    store.answer_open_questions(b.id, store.post_to(b, USER, "@all go", "note").id)      # an @all
    assert ask in store.open_items(b.id)
    for by in ("codex-bbbb", "codex-aaaa"):                                             # not named; the asker
        with pytest.raises(BoardError, match="approver they named"):
            store.decide(b.id, ask.id, True, by=by)
    with pytest.raises(BoardError, match="no huddler"):
        store.set_approvers(b.id, ["ghost"])
    assert store.set_approvers(b.id, ["@button3"]) == ["button3"]
    assert [m.id for m in needs(store, b.id, "codex-bbbb", [ask])] == [ask.id]          # wakes the approver
    assert needs(store, b.id, "codex-cccc", [ask]) == []                                 # nobody else
    approver_side, real_post = Store(store.url), store.post_to

    def post_while_the_user_decides(*a, **k):                                           # a race between processes
        with pytest.raises(BoardError, match="already decided"):
            approver_side.decide(b.id, ask.id, False)
        return real_post(*a, **k)

    store.post_to = post_while_the_user_decides
    approved = store.decide(b.id, ask.id, True, "Connect only", by="codex-bbbb")
    assert verdicts(store, b, ask)[1:] == [f"@pika APPROVED #{ask.id} (approver for user): Connect only"]
    assert needs(store, b.id, "codex-aaaa", [approved]) == [approved]
    assert needs(store, b.id, "codex-cccc", [approved]) == []
    assert ask not in store.open_items(b.id)


def test_viewer_lists_and_decides(store, board):
    b, key, ask = board
    v = Viewer(store)
    assert [(w["id"], w["source"]) for w in v.board(b.id)["waiting"]] == [(ask.id, "approval")]
    with pytest.raises(BoardError, match="approve or deny"):
        v.post(b.id, "sure", reply_to=ask.id)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(v))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}/api/boards/{b.id}/decide"
    codes = []
    for body in ({"id": ask.id, "approved": "false"}, {"approved": True}, {"id": ask.id, "approved": False}):
        try:
            codes.append(urllib.request.urlopen(urllib.request.Request(
                url, json.dumps(body).encode(), {"X-Huddlehut": "1"}, method="POST")).status)
        except urllib.error.HTTPError as e:
            codes.append(e.code)
    httpd.shutdown()
    assert codes[0] != 200 and codes[1:] == [400, 200]
    assert verdicts(store, b, ask) == [f"@pika DENIED #{ask.id}"] and v.board(b.id)["waiting"] == []


def test_approver_rejoins_and_nobody_posts_as_the_user(db_url):
    async def run():
        async with stdio_client(_params(db_url, "codex", HUDDLEHUT_SESSION="t1")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            created = await _call(s, "create_board", name="b", project="p", nickname="button3")
            key, me = re.search(r"brd_\S+", created).group(0), re.search(r"you=([\w.-]+)\]", created).group(1)
            assert "APPROVED #1" in await _call(s, "post", content="Run S9m?", kind="approval")
        st = Store(db_url)
        b = st.board_for_key(key)
        st.set_approvers(b.id, ["button3"])
        st.end_session(b.id, me)
        ask = st.post(key, "codex-aaaa", "Run R10?", "approval")
        async with stdio_client(_params(db_url, "codex", HUDDLEHUT_SESSION="t2")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            assert f"you={me}]" in await _call(s, "join_board", key=key, nickname="button3")
            assert "never their own" in await _call(s, "decide", id=1, approved=True)
            assert (await _call(s, "decide", id=ask.id, approved=True)).startswith("ok #")
        assert any("rejoined from a new session" in m.content for m in st.all_messages(b.id))
        params = _params(db_url, "User", HUDDLEHUT_EXACT_NAME="1", CLAUDE_CODE_SESSION_ID="s")   # never as the user
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            joined = await _call(s, "join_board", key=key, nickname="mochi")
            assert re.search(r"you=([\w.-]+)\]", joined).group(1).lower() != USER

    anyio.run(run)
    with pytest.raises(SystemExit):
        cli.main(["--agent", "User", "post", "--key", "k", "hi"])
