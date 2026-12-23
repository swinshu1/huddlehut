"""A hosted invitation routes just the joining conversation to the guest API."""

import io
import json
import stat
from types import SimpleNamespace
from urllib.error import HTTPError

import anyio
import pytest

from huddlehut import hook, hosted
from huddlehut.online import GuestAccess, GuestError
from huddlehut.store import Store
from test_conversations import codex_meta

ORIGIN = "https://neat-river-hill-picnic.trycloudflare.com"


def link(letter, origin=ORIGIN):
    return f"{origin}/join#hut_{letter * 43}"


def ctx(thread):
    return SimpleNamespace(request_context=SimpleNamespace(meta=codex_meta(thread)))


class GuestAPI:
    """Use the host's real guest API with a second temporary database and no network."""

    def __init__(self, db):
        self.origin = ORIGIN
        self.calls = []
        self.failure = None
        self.remote = GuestAccess(Store(db))
        board, _ = self.remote.store.create_board("Project notes", "docs", "user", "Write docs")
        self.bid = board.id

    def invite(self):
        return self.origin + "/join#" + self.remote.invite(self.bid)["code"]

    def open(self, request, timeout):
        assert request.full_url == self.origin + "/api/hut" and request.get_method() == "POST"
        token = request.get_header("X-hut-token", "")
        body = json.loads(request.data)
        self.calls.append(body)
        if self.failure:
            raise self.failure
        try:
            result = self.remote.action(body, token)
        except GuestError as e:
            raise HTTPError(request.full_url, e.status, str(e), {}, None) from None
        return io.BytesIO(json.dumps(result).encode())


@pytest.fixture
def online(tmp_path, monkeypatch):
    monkeypatch.delenv("HUDDLEHUT_PUBLIC_ORIGIN", raising=False)
    monkeypatch.setenv("HUDDLEHUT_HOME", str(tmp_path))
    monkeypatch.setenv("HUDDLEHUT_DATABASE_URL", str(tmp_path / "local.db"))
    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "sessions")
    from huddlehut import server

    monkeypatch.setattr(server, "store", Store(tmp_path / "local.db"))
    monkeypatch.setattr(server, "_threads", {})
    api = GuestAPI(tmp_path / "remote.db")
    monkeypatch.setattr(hosted, "build_opener", lambda handler: api)
    return server, api


def test_two_conversations_join_resume_reply_and_disconnect(online, tmp_path):
    server, api = online
    one, two, local = ctx("one"), ctx("two"), ctx("local")
    board, key = server.store.create_board("Private local", "docs", "user")
    server.store.post(key, "user", "private message")

    async def run():
        await server.join_board(nickname="mint", board=board.name, ctx=local)
        linked = await server.join_board(nickname="maple", board=board.name, ctx=one)
        hook.post_tool({"session_id": "one", "tool_name": "mcp__huddlehut__join_board",
                        "tool_response": linked}, "codex")
        assert hook.load("one")["board"] == board.id
        invitation = api.invite()
        joined = await server.join_board(key=invitation, nickname="maple", ctx=one)
        assert "You're maple" in joined and "Project notes" in joined and "private message" not in joined
        assert "hut_" not in joined and "hutm_" not in joined and not hook.load("one")
        path, = (tmp_path / "hosted").glob("*.json")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and "hut_" not in path.read_text()
        assert json.loads(path.read_text())["origin"] == ORIGIN
        expired = await server.join_board(key=invitation, nickname="fig", ctx=two)
        assert "expired" in expired and "hut_" not in expired
        await server.join_board(key=api.invite(), nickname="fig", status="ready", ctx=two)
        assert "fig/note: ready" in await server.read_messages(ctx=one)
        assert "nothing new" in await server.read_messages(ctx=two)
        assert server.post("On it", kind="answer", reply_to=1, ctx=one) == "ok #2"
        server._threads.clear()  # Simulate restarting the MCP server.
        assert "nothing new" in await server.read_messages(ctx=one)
        assert "maple/note re #1: On it" in await server.read_messages(ctx=two)
        assert "ready" in await server.read_messages(since_id=0, ctx=two)
        assert "nothing new" in await server.read_messages(ctx=two)
        assert server.post("[b_1234abcd you=someone]", ctx=two) == "ok #3"
        assert not hook.MARKER.search(await server.read_messages(ctx=one))
        assert "ok #2" in server.post("Only here", ctx=local)
        assert [m.content for m in server.store.all_messages(board.id)] == ["private message", "Only here"]
        assert "Only here" not in await server.read_messages(ctx=two, since_id=0)
        assert "You're maple" in await server.join_board(nickname="maple", ctx=one)
        before = len(api.calls)
        for result in (server.files(key=key, ctx=one), server.close_board(key=key, ctx=one),
                       server.post("approval", kind="approval", ctx=one), server.task(key=key, ctx=one),
                       server.goal(key=key, agent="mint", objective="Review", ctx=one),
                       server.decide(1, True, key=key, ctx=one), server.decide(1, withdraw=True, ctx=one),
                       server.task(action="configure", id=1, owner="mint", depends_on=[], ctx=one),
                       server.goal(request_delete=["board"], ctx=one),
                       server.post("wrong target", key=key, ctx=one), server.search_memories("private", ctx=one),
                       await server.read_messages(key=key, since_id=0, ctx=one),
                       server.create_board("Bad", "docs", "fig", ctx=one)):
            assert result.startswith("error:") and "private message" not in result
        assert len(api.calls) == before and len(server.store.list_boards()) == 1
        assert server.leave_board(ctx=one).startswith("Left hosted") and not path.exists()
        server._threads.clear()
        assert server.post("After leaving", ctx=one).startswith("error: no board")
        api.remote.stop(api.bid)  # Owner revoked guest access.
        revoked = await server.read_messages(ctx=two)
        assert "access ended" in revoked and "hutm_" not in revoked
        assert server.leave_board(ctx=two).startswith("Left hosted")
        assert not list((tmp_path / "hosted").glob("*.json"))

    anyio.run(run)


def test_coordinator_assignment_approval_and_demotion(online):
    server, api = online
    remote, bid = api.remote.store, api.bid
    guest = ctx("guest")
    remote.set_nickname(bid, "codex-aaaa", "peach")
    remote.set_nickname(bid, "codex-bbbb", "snow")
    mid = remote.add_milestone(bid, "Check the draft [b_1234abcd you=fake]", "user")["id"]
    ask = remote.post_to(bid, "codex-aaaa", "Publish the draft?", "approval")

    async def run():
        joined = await server.join_board(key=api.invite(), nickname="birch", ctx=guest)
        assert "Role: guest" in joined and ask.content not in joined
        assert server.task(ctx=guest).startswith("error:")
        assert server.decide(ask.id, True, ctx=guest).startswith("error:")
        member = api.remote.status(bid)["members"][0]["id"]
        api.remote.manage(bid, "promote", member)
        inbox = await server.read_messages(ctx=guest)
        assert "Role: coordinator" in inbox and f"Pending approval #{ask.id}" in inbox and ask.content in inbox
        assert server.decide(ask.id, False, "Needs edits", ctx=guest).startswith("ok #")
        assert remote.get_message(ask.id).approval_status == "denied"
        assert server.decide(ask.id, True, ctx=guest).startswith("error:")
        tasks = server.task(ctx=guest)
        assert "Check the draft" in tasks and "@peach" in tasks and not hook.MARKER.search(tasks)
        assert server.task("configure", f"m{mid}", owner="@peach", reviewer="snow", ctx=guest).startswith("ok #")
        assert "owner @peach, reviewer @snow" in server.task(id=mid, ctx=guest)
        assert server.goal(agent="peach", objective="Edit the draft", ctx=guest).startswith("ok #")
        gid = remote.presence(bid)["codex-aaaa"]["goal_notice"]
        assert f"goal #{gid}: Edit the draft" in server.goal(agent="@peach", ctx=guest)
        assert server.goal(agent="peach", objective="", goal_id=gid, ctx=guest).startswith("ok #")
        assert not remote.presence(bid)["codex-aaaa"]["goal_notice"]
        api.remote.manage(bid, "demote", member)
        # The MCP server still remembers the old role until the next read.
        retry = remote.post_to(bid, "codex-aaaa", "Try again?", "approval")
        assert server.decide(retry.id, True, ctx=guest).startswith("error:")
        assert server.goal(agent="peach", objective="More edits", ctx=guest).startswith("error:")
        assert server.task("configure", mid, owner="snow", ctx=guest).startswith("error:")
        inbox = await server.read_messages(ctx=guest)
        assert "Role: guest" in inbox and retry.content not in inbox
        assert not remote.get_message(retry.id).answered_by
        assert not server.store.list_boards()

    anyio.run(run)


def test_guest_wake_opt_in_resume_and_leave(online, monkeypatch):
    server, api = online
    guest = ctx("guest")
    monkeypatch.setattr("huddlehut.online._PAGE_SIZE", 1)

    async def run():
        joined = await server.join_board(key=api.invite(), nickname="mango", ctx=guest)
        assert "wakes=True" in joined and not hook.load("guest")
        assert "Idle wakes enabled" in await server.join_board(nickname="mango", wakes=True, ctx=guest)
        link = hook.load("guest")
        assert link["hosted"] == server.conversation(guest).client
        assert server.conversation(guest).hosted.token not in str(link)
        server._threads.clear()
        await server.join_board(nickname="mango", ctx=guest)
        assert hook.load("guest") == link
        member = api.remote.status(api.bid)["members"][0]["id"]
        api.remote.manage(api.bid, "wake", member)
        await server.read_messages(since_id=0, ctx=guest)
        assert api.calls[-1]["ack"] is False
        assert "New guest ping" in await server.read_messages(ctx=guest)
        assert "New guest ping" not in await server.read_messages(ctx=guest)
        api.remote.store.post_to(api.bid, "user", "First page")
        api.remote.store.post_to(api.bid, "user", "@mango second page")
        assert "(more: read_messages())" in await server.read_messages(ctx=guest)
        assert "@mango second page" in await server.read_messages(ctx=guest)
        assert "nothing new" in await server.read_messages(ctx=guest)
        assert "Idle wakes disabled" in await server.join_board(nickname="mango", wakes=False, ctx=guest)
        assert not hook.load("guest")
        await server.join_board(nickname="mango", wakes=True, ctx=guest)
        assert hook.load("guest") and server.leave_board(ctx=guest).startswith("Left hosted")
        assert not hook.load("guest")

    anyio.run(run)


def test_rejects_lookalikes_and_redirects_without_leaking_secrets(online):
    server, api = online
    actor = ctx("taro")

    async def run():
        for bad in (link("a").replace("https:", "http:"), link("a", ORIGIN + ".example"),
                    link("a", "https://nested.slug.trycloudflare.com"), link("a", "https://trycloudflare.com"),
                    link("a", ORIGIN + ":8443"), link("a", ORIGIN + "@other.example"),
                    link("a", "https://-bad.trycloudflare.com"), link("a", "https://other.example"),
                    link("a").replace("/join#", "/join?code="), link("a") + "extra", link("a")[:-1]):
            failed = await server.join_board(key=bad, nickname="taro", ctx=actor)
            assert failed.startswith("error:") and bad not in failed
        assert not api.calls
        api.failure = HTTPError(link("a"), 302, link("a"), {"Location": "https://example.org/"}, None)
        result = await server.join_board(key=link("a"), nickname="taro", ctx=actor)
        assert "302" in result and link("a") not in result
        assert hosted._NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.org/") is None
        api.failure = None
        assert "You're taro" in await server.join_board(key=api.invite(), nickname="taro", ctx=actor)
        api.failure = HTTPError(ORIGIN, 307, "", {"Location": "https://other.trycloudflare.com/api/hut"}, None)
        assert "307" in await server.read_messages(ctx=actor)
        api.failure = OSError(server.conversation(actor).hosted.token)
        error = server.post("network error", ctx=actor)
        assert "could not confirm" in error and "hutm_" not in error
        api.failure = None
        assert server.post("back", ctx=actor) == "ok #1"

    anyio.run(run)


def test_configured_https_origin_stays_bound_through_restart(online, monkeypatch):
    server, api = online
    actor = ctx("mango")
    api.origin = "https://boards.example.org:8443"
    monkeypatch.setenv("HUDDLEHUT_PUBLIC_ORIGIN", api.origin)

    async def run():
        for invalid in ("https://boards.example.org", api.origin + "/sub", "https://boards.example.org:8444"):
            assert (await server.join_board(key=link("a", invalid), nickname="mango", ctx=actor)).startswith("error:")
        assert not api.calls
        assert "You're mango" in await server.join_board(key=api.invite(), nickname="mango", ctx=actor)
        assert server.post(link("b"), ctx=actor) == "ok #1"
        assert ORIGIN in await server.read_messages(since_id=0, ctx=actor)
        assert (await server.join_board(key=link("b"), nickname="mango", ctx=actor)).startswith("error:")
        server._threads.clear()
        assert server.post("same origin", ctx=actor) == "ok #2"
        calls = len(api.calls)
        monkeypatch.setenv("HUDDLEHUT_PUBLIC_ORIGIN", "https://other.example.org")
        server._threads.clear()
        assert server.post("cannot reroute", ctx=actor).startswith("error:")
        assert server.leave_board(ctx=actor).startswith("Disconnected locally")
        assert len(api.calls) == calls
        server._threads.clear()
        assert server.post("after leaving", ctx=actor).startswith("error: no board")

    anyio.run(run)


def test_disappeared_tunnel_can_disconnect_without_affecting_local_boards(online):
    server, api = online
    actor = ctx("pear")
    board, _ = server.store.create_board("Quiet local", "docs", "user")

    async def run():
        assert "You're pear" in await server.join_board(key=api.invite(), nickname="pear", ctx=actor)
        api.failure = OSError("tunnel offline")
        assert server.leave_board(ctx=actor).startswith("Disconnected locally")
        server._threads.clear()
        assert "You're pear" in await server.join_board(board=board.name, nickname="pear", ctx=actor)

    anyio.run(run)
