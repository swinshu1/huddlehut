"""End-to-end guest access over a separate loopback server, without an external tunnel."""

import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from huddlehut.sharing import Sharing
from huddlehut.viewer import Viewer, make_handler


class LocalTunnel:
    def __init__(self, port):
        self.url = f"http://127.0.0.1:{port}"
        self.closed = False

    def running(self):
        return not self.closed

    def wait_ready(self):
        assert not self.closed

    def close(self):
        self.closed = True


@pytest.fixture
def viewer(store):
    v = Viewer(store)
    v.sharing = Sharing(store, v.lock, open_tunnel=LocalTunnel)
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(v)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            v.sharing.close()
            server.shutdown()
            thread.join()


def request(port, method, path, data=None, *, headers=None, status=200):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, json.dumps(data) if data is not None else None,
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        body = response.read()
        assert response.status == status, body
        return response.headers, json.loads(body) if body else None
    finally:
        conn.close()


def local(port, path, data, *, status=200):
    headers = {"Origin": f"http://127.0.0.1:{port}", "X-Huddlehut": "1"}
    response, body = request(port, "POST", path, data, headers=headers, status=status)
    assert "Access-Control-Allow-Origin" not in response
    return body


def test_guest_uses_local_history_and_owner_can_revoke(viewer):
    created = local(viewer, "/api/boards", {"name": "Release", "goal": "Ship", "project": "Internal"})
    board = "/api/boards/" + created["id"]
    assert not request(viewer, "GET", board)[1]["board"]["online"]
    first = local(viewer, board + "/post", {"content": "Change ready", "delivery": "update"})
    url = local(viewer, board + "/online", {"action": "invite"})["url"]
    origin, code = url.split("/join#")
    port = int(origin.rsplit(":", 1)[1])
    assert port != viewer
    headers = {"Origin": origin}
    for path in ("/api/boards", "/api/memory", board + "/usage", board):
        request(port, "GET", path, status=404)
    request(port, "POST", board + "/online", {"action": "invite"}, headers=headers, status=404)
    request(port, "POST", "/api/hut", {"action": "list"}, headers=headers, status=400)
    join = {"action": "join", "nickname": "maple", "code": code}
    request(port, "POST", "/api/hut", join, headers={"Origin": "https://unrelated.example"}, status=403)
    _, result = request(port, "POST", "/api/hut", join, headers=headers)
    request(port, "POST", "/api/hut", join, status=410)
    assert result["board"]["name"] == "Release" and "project" not in result["board"]
    public = result["board"]["id"]
    assert public != created["id"]
    guest = {**headers, "X-Hut-Token": result["token"]}
    read = {"action": "read", "boardId": public, "after": 0}
    _, data = request(port, "POST", "/api/hut", read, headers=guest)
    assert [m["id"] for m in data["messages"]] == [first["id"]]
    assert data["messages"][0]["content"] == "Change ready"
    post = {"action": "post", "boardId": public, "content": "Great!", "replyTo": first["id"]}
    request(port, "POST", "/api/hut", post, headers=guest)
    _, detail = request(viewer, "GET", board)
    assert [m["content"] for m in detail["stream"]] == ["Change ready", "Great!"]
    assert detail["stream"][-1]["name"] == "online[maple]"
    assert result["token"] not in str(detail) and code not in str(detail)
    member = detail["board"]["online"]["members"][0]
    assert member["nickname"] == "maple"
    assert {"maple", "all", "user"} <= set(detail["mentionNames"])
    local(viewer, board + "/online", {"action": "invite"})
    local(viewer, board + "/online", {"action": "revoke", "id": member["id"]})
    assert "maple" not in request(viewer, "GET", board)[1]["mentionNames"]
    request(port, "POST", "/api/hut", read, headers=guest, status=403)
    local(viewer, board + "/online", {"action": "stop"})
    with pytest.raises(OSError):
        request(port, "GET", "/api/hut")
    assert not request(viewer, "GET", board)[1]["board"]["online"]


def test_fresh_invites_share_one_route_and_cannot_restart_sharing(viewer):
    bid = local(viewer, "/api/boards", {"name": "Release"})["id"]
    other = local(viewer, "/api/boards", {"name": "Local"})["id"]
    path = f"/api/boards/{bid}/online"

    def online_boards():
        return {b["id"]: b["online"] for b in request(viewer, "GET", "/api/boards")[1]}

    assert online_boards() == {bid: False, other: False}
    first = local(viewer, path, {"action": "invite"})
    second = local(viewer, path, {"action": "next"})
    assert online_boards() == {bid: True, other: False}
    local(viewer, f"/api/boards/{other}/online", {"action": "next"}, status=404)
    origin, first_code = first["url"].split("/join#")
    second_origin, second_code = second["url"].split("/join#")
    assert origin == second_origin and first_code != second_code
    port = int(origin.rsplit(":", 1)[1])
    guests = []
    for code, nickname in [(first_code, "maple"), (second_code, "birch")]:
        join = {"action": "join", "nickname": nickname, "code": code}
        guests.append(request(port, "POST", "/api/hut", join)[1])
        request(port, "POST", "/api/hut", join, status=410)
    assert online_boards() == {bid: True, other: False}
    third = local(viewer, path, {"action": "next"})
    local(viewer, path, {"action": "revoke", "id": third["id"]})
    for guest in guests:
        request(port, "POST", "/api/hut", {"action": "leave", "boardId": guest["board"]["id"]},
                headers={"X-Hut-Token": guest["token"]})
    assert online_boards() == {bid: False, other: False}
    assert request(viewer, "GET", f"/api/boards/{bid}")[1]["board"]["online"] is None
    local(viewer, path, {"action": "next"}, status=404)
    local(viewer, path, {"action": "invite"})
    local(viewer, path, {"action": "stop"})
    local(viewer, path, {"action": "next"}, status=404)
    assert online_boards() == {bid: False, other: False}


def test_private_viewer_does_not_offer_cross_origin_sharing(viewer):
    bid = local(viewer, "/api/boards", {"name": "Private"})["id"]
    headers = {"Origin": "https://unrelated.example", "X-Huddlehut": "1"}
    request(viewer, "POST", f"/api/boards/{bid}/online", {"action": "invite"}, headers=headers, status=403)
    request(viewer, "POST", "/api/online/sync", {}, headers=headers, status=403)
    assert not request(viewer, "GET", f"/api/boards/{bid}")[1]["board"]["online"]
