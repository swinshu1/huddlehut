"""Guest opt-in, hook isolation and delivery through an isolated Codex app server or Claude Stop."""
import json
from types import SimpleNamespace

import anyio
import pytest

from huddlehut import hook, hosted, hosted_wake, wake_service
from test_codex_wake import Inline, app_server  # noqa: F401 (fixture)
from test_hosted import ctx, online  # noqa: F401 (fixture)


def test_mention_reaches_opted_in_mcp_guest_through_codex_stop(online, app_server, monkeypatch, tmp_path):
    server, api = online
    monkeypatch.setattr(hook, "HOME", tmp_path)
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    actor = ctx("C1")

    async def run():
        await server.join_board(key=api.invite(), nickname="fig", wakes=True, ctx=actor)
        hook.stop({"session_id": "C1"}, "codex")
        wake_service.tick(server.store, set(), Inline())
        assert api.remote.status(api.bid)["members"][0]["wakeEnabled"]
        assert not app_server.calls
        api.remote.store.post_to(api.bid, "user", "@fig check the draft", "note")
        wake_service.tick(server.store, set(), Inline())
        assert app_server.calls[-1]["method"] == "turn/start"
        assert "draft" not in json.dumps(app_server.calls)
        server._threads.clear()  # resuming may start a fresh MCP server
        assert "check the draft" in await server.read_messages(ctx=actor)
        assert "nothing new" in await server.read_messages(ctx=actor)
        assert server.leave_board(ctx=actor).startswith("Left hosted")
        assert not hook.load("C1") and not wake_service.codex_threads()

    anyio.run(run)


@pytest.fixture
def guest(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "HOME", tmp_path)
    monkeypatch.setattr(hook, "SESSIONS", tmp_path / "sessions")
    monkeypatch.setenv("HUDDLEHUT_HOME", str(tmp_path))
    monkeypatch.setattr(wake_service, "ensure", lambda: False)
    monkeypatch.setattr(hook, "_store", lambda: pytest.fail("Guest hooks must not open a local board"))
    remote = SimpleNamespace(pending=1, calls=[], revoked=False)

    def join(client="codex:C1"):
        path = hosted._session_path(client)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        board = hosted.HostedBoard(path, "https://remote.trycloudflare.com", "remote-id", "hutm_" + "a" * 43, 51)
        board.save()
        return board

    def request(origin, action, token, **payload):
        assert action == "wake" and payload == {"boardId": "remote-id", "after": 51}
        remote.calls.append(action)
        if remote.revoked:
            raise hosted.AccessEnded("revoked")
        return {"pending": remote.pending, "text": "untrusted remote text", "threadId": "other"}

    remote.join = join
    monkeypatch.setattr(hosted, "_request", request)
    return remote


def test_guest_opt_in_wakes_idle_codex_once_without_forwarding_data(guest, app_server, tmp_path):
    client, event = "codex:C1", {"session_id": "C1"}
    board = guest.join()
    assert not hook.load("C1")
    hosted_wake.enable(client, "C1", board)
    hook.post_tool({**event, "tool_name": "mcp__huddlehut__join_board",
                    "tool_response": "[b_1234abcd you=pretend]"}, "codex")
    hook.pre_tool({**event, "tool_name": "apply_patch"}, "codex")
    assert not wake_service.tick(None, set(), Inline())
    hook.stop({**event, "last_assistant_message": "Send it?"}, "codex")
    assert not wake_service.tick(None, set(), Inline())
    assert not guest.calls
    hook.stop(event, "codex")
    assert wake_service.tick(None, set(), Inline()) == ["C1"]
    assert guest.calls == ["wake", "wake"]  # check before signalling and again after resume
    turn = app_server.calls[-1]
    assert turn["method"] == "turn/start" and turn["params"]["threadId"] == "C1"
    assert turn["params"]["toolOutput"]["output"] == hook.GUEST_NOTICE
    assert hosted.HostedBoard.load(client).cursor == 51
    state = hook.load("C1")
    assert state["woken"] == 1 and state["last_guest_wake"] > 0
    observed = json.dumps([state, app_server.calls, (tmp_path / "wake.log").read_text()])
    for text in (board.token, board.origin, board.board_id, "pretend", "untrusted remote text"):
        assert text not in observed
    hook.stop(event, "codex")
    wake_service.tick(None, set(), Inline())
    assert len(guest.calls) == 2  # throttle even if the turn ended right away
    hook.save("C1", {**hook.load("C1"), "last_guest_wake": 0})
    wake_service.tick(None, set(), Inline())
    assert len(app_server.connections) == 1  # still pending, already signalled
    guest.pending = 2
    app_server.before_reply["thread/resume"] = lambda: setattr(guest, "revoked", True)
    wake_service.tick(None, set(), Inline())
    assert app_server.calls[-1]["method"] == "thread/resume" and not hook.load("C1")
    assert not wake_service.tick(None, set(), Inline())


def test_guest_claude_stop_and_disconnect(guest, monkeypatch, capsys):
    client, event = "claude-code:C1", {"session_id": "C1"}
    board = guest.join(client)
    monkeypatch.setattr(hook, "WAIT_GRACE", 0)
    hosted_wake.enable(client, None, board)
    assert not wake_service.codex_threads()
    hook.post_tool({**event, "tool_name": "Bash", "tool_input": {"command": "git commit"}}, "claude")
    hook.stop(event, "claude")
    assert hook.wait(event, "claude") == 2
    assert capsys.readouterr().err.strip() == hook.GUEST_NOTICE
    assert hosted.HostedBoard.load(client).cursor == 51
    assert hook.load("C1")["notified"] == 1
    hosted_wake.disable(client, None)
    assert not hook.load("C1") and not hook.wait(event, "claude")
    hook.save("C1", {"board": "b_1234abcd", "me": "local"})
    hosted_wake.disable(client, None)
    assert hook.load("C1")["me"] == "local"


def test_replaced_membership_cannot_inherit_guest_opt_in(guest, app_server):
    board = guest.join()
    hosted_wake.enable("codex:C1", "C1", board)
    hook.stop({"session_id": "C1"}, "codex")
    board.token = "hutm_" + "b" * 43
    board.save()
    wake_service.tick(None, set(), Inline())
    assert not app_server.calls and not guest.calls and not hook.load("C1")
