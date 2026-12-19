import json, re, threading, urllib.error, urllib.request  # noqa: E401
from concurrent.futures import ThreadPoolExecutor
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
    store.set_coordinators(b.id, ["codex-aaaa", "codex-bbbb"])
    with pytest.raises(BoardError, match="never their own"):
        store.decide(b.id, ask.id, True, by="codex-aaaa")
    with pytest.raises(BoardError, match="coordinator"):
        store.decide(b.id, ask.id, True, by="codex-cccc")
    assert not needs(store, b.id, "codex-aaaa", [ask])
    assert needs(store, b.id, "codex-bbbb", [ask]) == [ask]
    assert not needs(store, b.id, "codex-cccc", [ask])
    approved = store.decide(b.id, ask.id, True, "Connect only", by="codex-bbbb")
    assert verdicts(store, b, ask)[1:] == [f"@pika APPROVED #{ask.id} (coordinator for user): Connect only"]
    assert needs(store, b.id, "codex-aaaa", [approved]) == [approved]
    assert needs(store, b.id, "codex-cccc", [approved]) == []
    assert ask not in store.open_items(b.id)


def test_goal_deletion_is_bound_to_the_visible_batch(store, board):
    b, key, _ = board
    lead, other, owner = "codex-aaaa", "codex-bbbb", "codex-cccc"
    store.set_coordinators(b.id, [lead, other])
    store.set_goal(b.id, "Release")
    mid = store.add_milestone(b.id, "First", USER)["id"]
    child = store.add_milestone(b.id, "Next", USER, depends_on=[mid], owner=owner)["id"]
    goal = store.agent_goal(b.id, lead, owner, "Test", None)["goal_notice"]
    refs = ["board", mid, f"g{goal}"]
    request = store.request_goal_deletion(b.id, lead, refs)
    assert store.request_goal_deletion(b.id, other, refs[::-1]).id == request.id
    assert needs(store, b.id, other, [request]) == [request]
    with pytest.raises(BoardError, match="coordinator"):
        store.decide(b.id, request.id, True, by=owner)
    # Approval text, even when copied verbatim, has no executable action.
    copy = store.post(key, lead, request.content, "approval")
    store.decide(b.id, copy.id, True)
    assert store._milestone(b.id, mid)["text"] == "First"
    store.set_goal(b.id, "Revised")
    with pytest.raises(BoardError, match="changed"):
        store.decide(b.id, request.id, True)
    assert not verdicts(store, b, request) and store.presence(b.id)[owner]["goal_notice"] == goal
    store.decide(b.id, request.id, False)
    request = store.request_goal_deletion(b.id, lead, refs)
    viewer = Viewer(store)
    card = next(w for w in viewer.board(b.id)["waiting"] if w["id"] == request.id)
    assert card["deletion"]["unlink"] == [child]
    assert set(card["deletion"]["goals"]) == {"board", f"m{mid}", f"g{goal}"}
    store.decide(b.id, request.id, True, by=other)
    remaining, = store.milestones(b.id)
    assert remaining["id"] == child and remaining["state"] == "ready" and remaining["owner"] == owner
    assert not store.get_board(b.id).goal and not store.presence(b.id)[owner]["goal_notice"]
    assert not any("withdrawn" in m.content for m in store.all_messages(b.id) if m.id > request.id)
    with pytest.raises(BoardError, match="already decided"):
        viewer.decide(b.id, request.id, True, "")


def test_coordinator_reappointment_does_not_restore_a_deletion_request(store, board):
    b, _, _ = board
    lead = "codex-aaaa"
    store.set_coordinators(b.id, [lead])
    mid = store.add_milestone(b.id, "Keep", USER)["id"]
    request = store.request_goal_deletion(b.id, lead, [mid])
    store.set_coordinators(b.id, [])
    store.set_coordinators(b.id, [lead])
    assert request.id not in {m.id for m in store.open_items(b.id)}
    with pytest.raises(BoardError):
        store.decide(b.id, request.id, True)
    assert store.request_goal_deletion(b.id, lead, [mid]).id != request.id


def test_upgrade_removes_only_the_matching_approval_pin(store, board):
    b, _, ask = board
    store.db.execute("DELETE FROM settings WHERE key='approval_pins_migrated'")
    store.db.execute("UPDATE presence SET waiting=?, waiting_at=1 WHERE board_id=? AND agent=?",
                     (f"Waiting for your approval on #{ask.id}.", b.id, ask.author))
    store.set_waiting(b.id, "codex-bbbb", f"Should I review #{ask.id}?")
    store.decide(b.id, ask.id, False)
    view = Viewer(Store(store.url)).board(b.id)
    assert [w["author"] for w in view["waiting"]] == ["codex-bbbb"]
    assert view["stream"][0]["approval_status"] == "denied"


@pytest.mark.parametrize("legacy", [False, True])
def test_departure_retires_only_the_requesters_pending_approvals(store, board, legacy):
    b, key, ask = board
    other = store.post(key, "codex-bbbb", "Export report?", "approval")
    decided = store.post(key, ask.author, "Run checks?", "approval")
    verdict = store.decide(b.id, decided.id, True)
    if legacy:  # Older clients marked the session left without retiring its requests.
        store.db.execute("UPDATE presence SET state='left' WHERE board_id=? AND agent=?", (b.id, ask.author))
        store = Store(store.url)
    else:
        store.end_session(b.id, ask.author)
    assert store.open_items(b.id) == [other] and not verdicts(store, b, ask)
    assert store.get_message(ask.id).approval_status == "withdrawn"
    assert store.get_message(decided.id).answered_by == verdict.id
    with pytest.raises(BoardError, match="already decided"):
        store.decide(b.id, ask.id, True)


def test_only_one_concurrent_decision_wins(store, board):
    b, _, ask = board
    store.set_coordinators(b.id, ["codex-bbbb", "codex-cccc"])
    barrier = threading.Barrier(3)

    def decide(by):
        conn = Store(store.url)
        barrier.wait(timeout=10)
        try:
            return conn.decide(b.id, ask.id, by != USER, by=by).content
        except BoardError as error:
            assert "already decided" in str(error)
            return None

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(decide, [USER, "codex-bbbb", "codex-cccc"]))
    assert results.count(None) == 2
    assert verdicts(store, b, ask) == [result for result in results if result]


def test_upgrade_includes_only_active_approvers_once(store, board):
    b, key, ask = board
    store.end_session(b.id, "codex-cccc")
    store.db.execute("INSERT INTO settings (key, value) VALUES (?, ?)",
                     (f"approvers:{b.id}", json.dumps(["codex-bbbb", "codex-cccc"])))
    upgraded = Store(store.url)
    assert not upgraded._one("SELECT 1 FROM settings WHERE key=?", (f"approvers:{b.id}",))
    upgraded.touch(b.id, "codex-cccc")
    assert upgraded.coordinators(b.id) == ["codex-bbbb"]
    upgraded.decide(b.id, ask.id, True, by="codex-bbbb")
    upgraded.agent_goal(b.id, "codex-bbbb", "acorn4", "Check release", None)
    upgraded.end_session(b.id, "codex-cccc")
    assert any("agent goal" in m.content for m in upgraded.unread(b.id, "codex-bbbb", wake_only=True))
    upgraded.set_coordinators(b.id, [])
    reopened = Store(store.url)
    assert reopened.coordinators(b.id) == []
    assert not reopened.unread(b.id, "codex-bbbb", wake_only=True)
    another = reopened.post(key, "codex-aaaa", "Ship release?", "approval")
    assert not needs(reopened, b.id, "codex-bbbb", [another])
    with pytest.raises(BoardError, match="coordinator"):
        reopened.decide(b.id, another.id, True, by="codex-bbbb")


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


def test_active_coordinator_restarts_but_nickname_reuse_does_not_grant_approval(db_url):
    async def run():
        async with stdio_client(_params(db_url, "codex", HUDDLEHUT_SESSION="t1")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            created = await _call(s, "create_board", name="b", project="p", nickname="button3")
            key, me = re.search(r"brd_\S+", created).group(0), re.search(r"you=([\w.-]+)\]", created).group(1)
            assert "APPROVED #1" in await _call(s, "post", content="Run S9m?", kind="approval")
        st = Store(db_url)
        b = st.board_for_key(key)
        st.set_coordinators(b.id, [me])
        ask = st.post(key, "codex-aaaa", "Run R10?", "approval")
        async with stdio_client(_params(db_url, "codex", HUDDLEHUT_SESSION="t1")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            assert f"you={me}]" in await _call(s, "join_board", key=key, nickname="button3")
            assert "never their own" in await _call(s, "decide", id=1, approved=True)
            assert "requester" in await _call(s, "decide", id=ask.id, withdraw=True)
            assert "error:" in await _call(s, "decide", id=1, approved=True, withdraw=True)
            assert "Withdrawn #1" in await _call(s, "decide", id=1, withdraw=True)
            assert st.open_items(b.id) == [ask] and not verdicts(st, b, st.get_message(1))
            with pytest.raises(BoardError, match="already decided"):
                st.decide(b.id, 1, True)
            assert (await _call(s, "decide", id=ask.id, approved=True)).startswith("ok #")
        st.end_session(b.id, me)
        assert st.coordinators(b.id) == []
        another = st.post(key, "codex-aaaa", "Run R11?", "approval")
        async with stdio_client(_params(db_url, "codex", HUDDLEHUT_SESSION="t2")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            assert f"you={me}]" in await _call(s, "join_board", key=key, nickname="button3")
            assert "coordinator" in await _call(s, "decide", id=another.id, approved=True)
        assert another in st.open_items(b.id)
        params = _params(db_url, "User", HUDDLEHUT_EXACT_NAME="1", CLAUDE_CODE_SESSION_ID="s")   # never as the user
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            joined = await _call(s, "join_board", key=key, nickname="mochi")
            assert re.search(r"you=([\w.-]+)\]", joined).group(1).lower() != USER

    anyio.run(run)
    with pytest.raises(SystemExit):
        cli.main(["--agent", "User", "post", "--key", "k", "hi"])
