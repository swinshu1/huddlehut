import time

from huddlehut.graph import board_graph, short
from huddlehut.store import IDLE_AFTER, USER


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


def test_viewer_serves_the_3d_page_and_graph(store):
    import json
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from huddlehut.viewer import Viewer, make_handler
    b, _ = store.create_board("b", "p", "codex-aaaa")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Viewer(store)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        assert b"3d-force-graph" in urllib.request.urlopen(f"{base}/3d").read()
        g = json.load(urllib.request.urlopen(f"{base}/api/boards/{b.id}/graph"))
        assert g["board"] == "b" and g["nodes"][0]["user"]
    finally:
        httpd.shutdown()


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
