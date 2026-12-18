import time
import urllib.request
from urllib.error import HTTPError

import pytest

from huddlehut.graph import board_graph, short
from huddlehut.store import IDLE_AFTER, USER
from test_goal import board_json, send, served  # noqa: F401


def test_short_status_drops_noise_and_keeps_5_to_10_words():
    assert short("CLAIM primary S9x. Account Center shows `michelle@x.com` (verified)") == "primary S9x Account Center shows"
    assert short("Monitoring exclusive m.sun Gate A and final primary/S9 evidence closeout; no duplicate live input.") \
        == "Monitoring exclusive m.sun Gate A and final evidence closeout"
    assert short(" ".join(["word"] * 14)).endswith("…")


def test_graph_links_who_waits_on_whom(store):
    b, key = store.create_board("b", "p", "codex-aaaa")
    for agent, nick in (("codex-aaaa", "pika"), ("codex-bbbb", "lark"), ("codex-cccc", "sage")):
        store.set_nickname(b.id, agent, nick)
    store.post(key, "codex-aaaa", "Running S9m on Connect, whole sequence", "status")
    q = store.post(key, "codex-aaaa", "@lark post the packet hash?", "question")
    ask = store.post(key, "codex-bbbb", "Run the candidate on primary?", "approval")
    store.post(key, "codex-bbbb", "@pika on it", "note")                       # recent talk: a faint link
    store.db.execute("UPDATE presence SET seen_at = ? WHERE agent = 'codex-cccc'", (time.time() - IDLE_AFTER - 60,))
    g = board_graph(store, b.id)
    nodes = {n["id"]: n for n in g["nodes"]}
    assert nodes[USER]["user"] and nodes["codex-aaaa"]["status"] == "Running S9m on Connect, whole sequence"
    assert "codex-cccc" not in nodes                                            # idle and linked to nobody
    links = {(lk["source"], lk["target"]): lk for lk in g["links"]}
    assert links[("codex-aaaa", "codex-bbbb")]["open"] and links[("codex-aaaa", "codex-bbbb")]["id"] == q.id
    assert links[("codex-bbbb", USER)]["kind"] == "approval" and links[("codex-bbbb", USER)]["id"] == ask.id
    assert links[("codex-bbbb", "codex-aaaa")]["open"] is False


def test_graph_toggles_share_the_board_coordinators(served):
    store, base = served
    b, key = store.create_board("b", "p", USER)
    for agent, name in (("lead", "ash"), ("backup", "fig"), ("owner", "bean")):
        store.set_nickname(b.id, agent, name)
    assert b"3d-force-graph" in urllib.request.urlopen(f"{base}/3d").read()
    url = f"{base}/api/boards/{b.id}/coordinators"
    send(url, {"agents": ["lead"]})
    send(url, {"agent": "backup", "enabled": True})
    ask = store.post(key, "owner", "Ship release?", "approval")
    graph = board_json(base, b.id + "/graph")
    assert graph["board"] == "b" and graph["nodes"][0]["user"]
    assert {n["id"] for n in graph["nodes"] if n["coordinator"]} == {"lead", "backup"}
    assert {link["target"] for link in graph["links"] if link["id"] == ask.id} == {USER, "lead", "backup"}
    for invalid in ({"agent": "lead", "enabled": "false"}, {"agents": ["owner", "ghost"]},
                    {"agents": ["lead", "owner"], "previous": ["lead"]}):
        with pytest.raises(HTTPError):
            send(url, invalid)
    assert set(board_json(base, b.id)["coordinators"]) == {"lead", "backup"}
    send(url, {"agent": "lead", "enabled": False})
    assert board_json(base, b.id)["coordinators"] == ["backup"]


def test_plain_wording_comes_from_claude_once_and_is_cached(monkeypatch):
    from types import SimpleNamespace
    from huddlehut import graph
    calls = []

    class Messages:
        def parse(self, **kw):
            calls.append(kw)
            assert kw["model"] == graph.PLAIN_MODEL and kw["output_config"] == {"effort": "low"}
            items = [graph.Plain(id="0", plain="Testing a fix on the clean test account.")]
            return SimpleNamespace(stop_reason="end_turn", parsed_output=graph.Plains(items=items))

    fake = SimpleNamespace(beta=SimpleNamespace(messages=Messages()))
    monkeypatch.setattr(graph, "_plain", {}), monkeypatch.setattr(graph, "_asked", set())
    text, wanted = "CLAIM Connect S9m run2 packet 9d357c32; preflight next", []
    assert graph.plain(text, 10, wanted) == "Connect S9m run2 packet preflight next" and wanted == [text]
    graph.rewrite(wanted, client=fake)
    again = []
    assert graph.plain(text, 10, again) == "Testing a fix on the clean test account" and again == []
    assert len(calls) == 1
