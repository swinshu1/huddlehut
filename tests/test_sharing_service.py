"""Restart real viewer processes around a single detached, loopback-only guest service."""

import re
import select
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from tempfile import TemporaryDirectory

import pytest

from huddlehut import sharing_service, viewer
from huddlehut.store import Store, USER
from test_viewer_online import LocalTunnel, local, request


if __name__ == "__main__":
    # The viewer still starts its own detached service. Only the tunnel is a stand-in.
    if sys.argv[1] == "viewer":
        sharing_service.COMMAND = [sys.executable, __file__, "service"]
        viewer.serve(port=0, open_browser=False)
    else:
        sharing_service.IDLE_SECONDS = 2
        sharing_service.serve(open_tunnel=LocalTunnel)


@contextmanager
def owner(shutdown=signal.SIGINT):
    with subprocess.Popen([sys.executable, __file__, "viewer"], stdout=subprocess.PIPE, text=True) as process:
        try:
            assert select.select([process.stdout], [], [], 10)[0], "Viewer failed to start"
            started = re.search(r"http://127\.0\.0\.1:(\d+)", process.stdout.readline())
            assert started
            yield int(started[1])
        finally:
            process.send_signal(shutdown)
            try:
                assert process.wait(timeout=5) == (0 if shutdown == signal.SIGINT else -shutdown)
            except subprocess.TimeoutExpired:
                process.kill()
                raise


@pytest.fixture
def board(monkeypatch):
    # Keep the Unix socket path short on macOS and make cloudflared unavailable.
    with TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setenv("HUDDLEHUT_DATABASE_URL", home + "/board.db")
        store = Store()
        board, _ = store.create_board("Release", "Demo", USER)
        client = sharing_service.SharingClient(store)
        try:
            yield "/api/boards/" + board.id
        finally:
            if client.status(board.id):
                client.change(board.id, "stop")
            deadline = time.monotonic() + 5
            while client.path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not client.path.exists()


@pytest.mark.parametrize("shutdown", [signal.SIGINT, signal.SIGKILL], ids=["quit", "crash"])
def test_guest_stays_connected_across_viewer_restart(board, shutdown):
    online = board + "/online"
    with owner(shutdown) as first:
        origin, code = local(first, online, {"action": "invite"})["url"].split("/join#")
        port = int(origin.rsplit(":", 1)[1])
        join = {"action": "join", "code": code, "nickname": "maple"}
        _, session = request(port, "POST", "/api/hut", join, headers={"Origin": origin})

        def guest(action, **fields):
            data = {"boardId": session["board"]["id"], "action": action, **fields}
            headers = {"Origin": origin, "X-Hut-Token": session["token"]}
            return request(port, "POST", "/api/hut", data, headers=headers)[1]

        member = guest("read")["me"]
        local(first, online, {"action": "promote", "id": member["id"]})
        spare = local(first, online, {"action": "next"})

    # No viewer is running. The original guest URL and membership must still work.
    page = guest("read")
    assert page["me"] == {**member, "role": "coordinator"}
    assert page["wakeId"]
    guest("post", content="Still here")

    with owner() as second:
        assert request(second, "GET", "/api/boards")[1][0]["online"]
        _, detail = request(second, "GET", board)
        status = detail["board"]["online"]
        assert status["members"][0]["id"] == member["id"]
        assert status["invites"][0]["id"] == spare["id"]
        assert detail["stream"][-1]["content"] == "Still here"
        local(second, online, {"action": "demote", "id": member["id"]})
        assert guest("read")["me"] == member
        request(port, "POST", "/api/hut", join, status=410)
        join["code"], join["nickname"] = spare["url"].split("#")[1], "fern"
        assert request(port, "POST", "/api/hut", join)[1]["board"] == session["board"]
        local(second, online, {"action": "stop"})
        with pytest.raises(OSError):
            request(port, "GET", "/api/hut")
        assert not request(second, "GET", board)[1]["board"]["online"]


def test_concurrent_viewers_control_one_share(board):
    client = sharing_service.SharingClient(Store())
    online = board + "/online"
    with owner() as first, owner() as second:
        assert not request(first, "GET", board)[1]["board"]["online"]
        assert not client.path.exists()
        with ThreadPoolExecutor(max_workers=2) as pool:
            links = list(pool.map(lambda port: local(port, online, {"action": "invite"}), [first, second]))
        assert len({link["url"].split("#")[0] for link in links}) == 1
        assert client.path.stat().st_mode & 0o777 == 0o600
        assert client.path.parent.stat().st_mode & 0o777 == 0o700
        local(first, online, {"action": "revoke", "id": links[1]["id"]})
        pending = request(second, "GET", board)[1]["board"]["online"]["invites"]
        assert [i["id"] for i in pending] == [links[0]["id"]]
        local(second, online, {"action": "revoke", "id": links[0]["id"]})
        assert not request(first, "GET", board)[1]["board"]["online"]
