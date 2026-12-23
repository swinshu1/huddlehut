"""The read-only board viewer: JSON API and page."""

import json
import re
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from huddlehut.mentions import wake_requests
from huddlehut.store import CUTE_NAMES, BoardError
from huddlehut.viewer import Viewer, make_handler


@pytest.fixture
def served(store):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Viewer(store)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield store, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def get(url):
    with urllib.request.urlopen(url) as r:
        body = r.read()
        return json.loads(body) if r.headers["Content-Type"].startswith("application/json") else body.decode()


def test_page_is_served(served):
    _, base = served
    page = get(base + "/")
    assert "<title>huddle hut</title>" in page and "/api/boards" in page
    avatars = re.findall(r'<(?:g|symbol)\b[^>]*\bid="avatar-([^"]+)"', page)
    for name in CUTE_NAMES:
        assert avatars.count(name) == 1, name


def test_boards_board_and_transcript(served):
    store, base = served
    board, key = store.create_board("parser", "repo-x", "claude-code-1a2b", goal="new parser")
    closed, ckey = store.create_board("old", "repo-x", "codex-3f2a")
    store.touch(board.id, "claude-code-1a2b")
    store.set_nickname(board.id, "claude-code-1a2b", "mochi")
    store.set_model(board.id, "claude-code-1a2b", "claude-opus-5-5")
    store.post(key, "claude-code-1a2b", "rewriting the lexer", "status")
    q = store.post(key, "codex-3f2a", "spans on AST nodes?", "question")
    store.post(key, "claude-code-1a2b", "yes", "answer", reply_to=q.id)
    store.post(key, "codex-3f2a", "post when seeds rebuilt", "promise")
    store.claim(board.id, "claude-code-1a2b", ["src/lexer.py"], lock=True)
    store.close_board(ckey, "codex-3f2a")

    boards = get(base + "/api/boards")
    assert [b["name"] for b in boards] == ["parser", "old"]           # open first
    assert boards[0]["active_agents"] == 1 and boards[0]["messages"] == 4

    d = get(f"{base}/api/boards/{board.id}")
    assert d["board"]["goal"] == "new parser"
    assert {"mochi", "claude-code-1a2b", "1a2b", "claude", "all", "user"} <= set(d["mentionNames"])
    assert "3f2a" not in d["mentionNames"]  # Only present in past messages.
    assert [m["id"] for m in d["stream"]] == sorted(m["id"] for m in d["stream"]) and len(d["stream"]) == 4
    assert d["message_count"] == 4
    agent = d["agents"]["claude-code-1a2b"]
    assert agent["name"] == "mochi" and agent["model"] == "opus 5.5"
    assert agent["files"] == [{"path": "src/lexer.py", "locked": True}]
    by_kind = {m["kind"]: m for m in d["stream"]}
    assert by_kind["promise"]["open"] is True and by_kind["question"]["open"] is False   # answered
    assert by_kind["answer"]["reply_snippet"] == "spans on AST nodes?"
    assert by_kind["status"]["name"] == "mochi" and by_kind["promise"]["name"] == "3f2a"
    assert by_kind["status"]["content"] == "rewriting the lexer"
    assert not by_kind["status"].get("content_html")
    assert d["waiting"] == []

    store.set_waiting(board.id, "claude-code-1a2b", "Should I rerun the measurement?")
    q2 = store.post(key, "codex-3f2a", "@user ok to drop the old seeds?", "question")
    w = get(f"{base}/api/boards/{board.id}")["waiting"]
    assert {(x["source"], x["name"]) for x in w} == {("session", "mochi"), ("board", "3f2a")}
    store.post(key, "claude-code-1a2b", "user said yes", "answer", reply_to=q2.id)
    store.set_waiting(board.id, "claude-code-1a2b", None)
    assert get(f"{base}/api/boards/{board.id}")["waiting"] == []


def test_markdown_stream_and_waiting_bodies_preserve_raw_content(served):
    store, base = served
    author, waiting_agent = "codex-3f2a", "claude-code-1a2b"
    board, key = store.create_board("parser", "repo-x", author)
    store.set_nickname(board.id, author, "mochi")
    original = store.post(key, author, "Review the lexer changes", "note")
    literal = f"@mochi #{original.id} src/lexer.py\n**literal**"
    content = (
        f"## Parser update\n\n@mochi **Ready** for *review*. See #{original.id} and src/lexer.py.\n\n"
        "- Preserve spans\n- Check token order\n\n"
        "[Design notes](https://example.org/design)\n\n"
        f"```text\n{literal}\n```\n\n"
        "    indented example\n\nNext steps."
    )
    result = store.post(key, author, content, "result", reply_to=original.id)
    ask = "@user **Approve** the parser update?"
    question = store.post(key, author, ask, "question")
    session_question = "Should I run **the checks** with `make test`?"
    store.set_waiting(board.id, waiting_agent, session_question)
    user_message = "@mochi\n\n**Review notes** are ready."
    url = f"{base}/api/boards/{board.id}"
    reply = post(url + "/post", {"X-Huddlehut": "1"}, {"content": user_message})
    fenced = "```text\n  code line\n```"
    broadcast = post(url + "/post", {"X-Huddlehut": "1"}, {"content": fenced})
    table = (
        "[guide]: https://example.org/guide\n\nReview notes\n\n"
        "| Module | Main findings |\n| --- | ---: |\n| Buyer | Read [guide]. |"
    )
    shared = post(url + "/post", {"X-Huddlehut": "1"}, {"content": table})

    data = get(url)
    stream = {message["id"]: message for message in data["stream"]}
    assert stream[result.id]["content"] == content
    assert stream[result.id]["reply_to"] == original.id
    assert stream[result.id]["reply_snippet"] == "Review the lexer changes"
    formatted = stream[result.id]["content_html"]
    assert "<h2>Parser update</h2>" in formatted
    assert "<strong>Ready</strong> for <em>review</em>" in formatted
    assert "<ul>" in formatted and "<li>Preserve spans</li>" in formatted and "<li>Check token order</li>" in formatted
    assert 'href="https://example.org/design"' in formatted
    blocks = re.findall(r"<pre><code(?: [^>]*)?>(.*?)</code></pre>", formatted, re.S)
    assert [block.rstrip() for block in blocks] == [literal, "indented example"]
    assert stream[reply["id"]]["content"] == user_message
    assert "<strong>Review notes</strong>" in stream[reply["id"]]["content_html"]
    assert stream[broadcast["id"]]["content"] == "@all\n\n" + fenced
    assert '<pre><code class="language-text">  code line\n</code></pre>' in stream[broadcast["id"]]["content_html"]
    shared_html = stream[shared["id"]]["content_html"]
    assert "<th>Module</th>" in shared_html and "<td>Buyer</td>" in shared_html
    assert 'href="https://example.org/guide"' in shared_html

    waiting = {item["source"]: item for item in data["waiting"]}
    assert waiting["board"]["id"] == question.id and waiting["board"]["content"] == ask
    assert "<strong>Approve</strong>" in waiting["board"]["content_html"]
    assert waiting["session"]["content"] == session_question
    assert "<strong>the checks</strong>" in waiting["session"]["content_html"]
    assert "<code>make test</code>" in waiting["session"]["content_html"]


def test_choice_card_answers_only_its_question_and_leaves_the_post_and_approval_intact(store):
    author = "codex-3f2a"
    board, key = store.create_board("profile", "repo", author)
    store.set_nickname(board.id, author, "mochi")
    prompt = "@user After [these checks](javascript:alert(1)), how many **runs**?"
    ask = prompt + "\n\n- **3 runs** (Recommended) — confirm consistency\n- **1 run**"
    question = store.post(key, author, ask, "question")
    approval = store.post(key, author, ask, "approval")
    numbered = store.post(key, author, "@user Which target?\n1. **Region: EU** (recommended) — local\n"
                                       "2. **Release — staging only** — fast", "question")
    bullets = store.post(key, author, "@user Which format?\n- PDF\n- Markdown", "question")
    viewer = Viewer(store)
    data = viewer.board(board.id, threads=True)
    cards = {w["id"]: w for w in data["waiting"]}
    card = cards[question.id]
    assert card["content"] == ask and "<ul>" in card["content_html"]
    assert card["prompt"]["content"] == prompt and "<strong>runs</strong>" in card["prompt"]["content_html"]
    assert "href=" not in card["prompt"]["content_html"]
    assert card["choices"] == [{"label": "3 runs", "detail": "confirm consistency", "recommended": True},
                               {"label": "1 run", "detail": "", "recommended": False}]
    assert cards[numbered.id]["choices"][0] == {"label": "Region: EU", "detail": "local", "recommended": True}
    assert cards[numbered.id]["choices"][1]["label"] == "Release — staging only"
    assert [o["label"] for o in cards[bullets.id]["choices"]] == ["PDF", "Markdown"]
    assert "choices" not in cards[approval.id] and all("choices" not in m for m in data["stream"])
    viewer.post(board.id, card["choices"][0]["label"], reply_to=question.id)
    answer = store.all_messages(board.id)[-1]
    assert (answer.content, answer.target, answer.reply_to) == ("@mochi 3 runs", author, question.id)
    assert {w["id"] for w in viewer.board(board.id)["waiting"]} == {approval.id, numbered.id, bullets.id}


def test_ambiguous_lists_stay_markdown(store):
    board, key = store.create_board("review", "repo", "codex-3f2a")
    for body in ("Steps:\n1. Build\n2. Run", "Ready?\n- [ ] Build\n- [x] Test", "Ready?\n- Build\n-",
                 "Ready?\n```\n1. A\n2. B\n```", "Ready?\n1. `a`\n2. b", "Which?\n1. A\n2. A",
                 "Which?\n1. [A](https://example.org)\n2. B", "Which?\n1. A\n2. B\n\nMore context.",
                 "Which?\n1. A\n   - nested\n2. B", "Which?\n1. A (recommended)\n2. B (recommended)"):
        store.post(key, "codex-3f2a", "@user " + body, "question")
    for card in Viewer(store).board(board.id)["waiting"]:
        assert "choices" not in card and "prompt" not in card, card["content"]


def test_older_posts_with_joined_table_boundaries(served):
    store, base = served
    author = "codex-3f2a"
    board, key = store.create_board("review", "parser", author)
    table = "| Module | Result |\n|---|:---:|\n| Parser | **OK** |\n| Lexer | a\\|b |"
    original = f"@mochi findings\n\n{table}\n\nNext: `build`."
    joined = original.replace("\n\n", " ")
    # Compare with a fresh post through the viewer. Older clients wrote both
    # surrounding paragraphs on the same lines as the outer pipes.
    for text in (original, joined, f"~~~text\n{joined}\n~~~", joined.replace("|---|", "|---|---|---|")):
        store.post(key, author, text, "result")
    fresh, old, code, invalid = get(f"{base}/api/boards/{board.id}")["stream"]
    assert fresh["content"] == original and old["content"] == joined
    assert old["content_html"] == fresh["content_html"]
    assert "<th>Module</th>" in old["content_html"] and "<td>Lexer</td>" in old["content_html"]
    assert "<p>Next: <code>build</code>.</p>" in old["content_html"]
    assert joined in code["content_html"] and "<table>" not in code["content_html"]
    assert "<table>" not in (invalid["content_html"] or "")


def test_markdown_only_links_http_urls_and_keeps_raw_html_and_images_inert(served):
    store, base = served
    board, key = store.create_board("parser", "repo-x", "codex-3f2a")
    content = (
        "[HTTPS](https://example.org/design) and [HTTP](http://example.org/status)\n\n"
        "[script URL](javascript:void%280%29) [data URL](data:text/plain,example) "
        "[local URL](file:///tmp/viewer.txt) [relative URL](notes.md) "
        "[protocol-relative URL](//example.org/notes) [email](mailto:user@example.org)\n\n"
        '<mark data-example="true">literal markup</mark>\n\n'
        "![Figure](https://example.org/figure.png)"
    )
    store.post(key, "codex-3f2a", content, "note")

    message = get(f"{base}/api/boards/{board.id}")["stream"][0]
    assert message["content"] == content
    formatted = message["content_html"]
    assert re.findall(r'<a\s[^>]*?\bhref="([^"]+)"', formatted) == [
        "https://example.org/design",
        "http://example.org/status",
    ]
    assert "<img" not in formatted
    assert "<mark" not in formatted and "literal markup" in formatted


def test_memory_list_and_search(served):
    store, base = served
    board, key = store.create_board("ci", "repo-y", "a")
    store.add_memories(board.id, "repo-y", [
        {"title": "Pin base images", "technique": "Pin by digest.", "when_to_apply": "CI flakes after image updates",
         "tags": ["ci", "docker"]},
        {"title": "Claim files first", "technique": "Claim before editing.", "when_to_apply": "Shared checkout",
         "tags": ["coordination"]},
    ])
    assert {m["title"] for m in get(base + "/api/memory")["lessons"]} == {"Pin base images", "Claim files first"}
    hits = get(base + "/api/memory?q=docker%20flakes")["lessons"]
    assert hits[0]["title"] == "Pin base images" and hits[0]["board_name"] == "ci"


def test_unknown_board_is_404(served):
    _, base = served
    with pytest.raises(urllib.error.HTTPError) as e:
        get(base + "/api/boards/b_nope")
    assert e.value.code == 404


def post(url, headers=None, body=None):
    data = json.dumps(body).encode() if body is not None else b""
    headers = {**(headers or {}), "Content-Type": "application/json"} if data else headers
    req = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def test_discussion_comments_leave_requests_open_and_only_wake_mentions(served):
    store, base = served
    board, key = store.create_board("Release", "parser", "user")
    url = f"{base}/api/boards/{board.id}"
    headers = {"X-Huddlehut": "1"}
    store.set_nickname(board.id, "codex-1111", "fig")
    store.set_nickname(board.id, "codex-2222", "ash")
    question = store.post(key, "codex-1111", "@user Which archive?", "question")
    approval = store.post(key, "codex-1111", "Publish archive?", "approval")
    note = post(url + "/post", headers, {"thread": approval.id, "content": "Checking release notes"})
    ping = post(url + "/post", headers, {"thread": question.id, "content": "@fig verify checksum"})
    feed = get(url + "?threads=1")
    assert {m["id"] for m in feed["waiting"]} == {question.id, approval.id}
    assert [m["id"] for m in feed["stream"]] == [approval.id, question.id]
    assert all(m["open"] and m["replies"] == 1 for m in feed["stream"])
    assert feed["stream"][0]["latest"]["content"] == "Checking release notes"
    assert len(get(url)["stream"]) == 4
    assert not wake_requests(store, {"board": board.id, "me": "codex-2222"})
    request, = wake_requests(store, {"board": board.id, "me": "codex-1111"})
    assert request.id == ping["id"]

    topic = get(f"{url}?thread={note['id']}")
    assert topic["topic"]["id"] == approval.id
    assert [m["id"] for m in topic["stream"]] == [approval.id, note["id"]]
    assert topic["stream"][1]["delivery"] == "update"
    post(url + "/post", headers, {"reply_to": question.id, "content": "Use the signed archive"})
    assert [m["id"] for m in get(url)["waiting"]] == [approval.id]


def test_task_discussion_poll_and_older_replies(served):
    store, base = served
    board, key = store.create_board("Release", "parser", "user")
    mid = store.add_milestone(board.id, "Publish archive", "user")["id"]
    url = f"{base}/api/boards/{board.id}"
    task = f"{url}?task={mid}"
    with urllib.request.urlopen(task) as r:
        assert json.load(r)["stream"] == []
        poll = urllib.request.Request(task, headers={"If-None-Match": r.headers["ETag"]})
    with pytest.raises(urllib.error.HTTPError) as e:
        get(poll)
    assert e.value.code == 304 and e.value.read() == b""

    root = post(url + "/post", {"X-Huddlehut": "1"}, {"task": mid, "content": "Verify archive"})["id"]
    assert get(poll)["topic"]["id"] == root
    replies = [store.post(key, "codex-1111", f"Build {n}", task=mid).id for n in range(51)]
    store.post(key, "codex-1111", "Separate work")
    page = get(task)
    assert page["topic"]["more"] and page["message_count"] == 1 + len(replies)
    latest = [m["id"] for m in page["stream"]]
    older = get(f"{url}?thread={root}&before={latest[1]}")
    assert not older["topic"]["more"] and latest[0] == root
    assert [m["id"] for m in older["stream"]] + latest[1:] == [root, *replies]
    addressed = get(f"{url}?thread={replies[0]}")
    assert [m["id"] for m in addressed["stream"]] == [root, replies[0]]


def test_end_session_frees_files_and_tells_the_board(served):
    store, base = served
    board, key = store.create_board("b", "p", "claude-code-1a2b")
    store.touch(board.id, "codex-3f2a")
    store.set_nickname(board.id, "codex-3f2a", "acorn")
    store.claim(board.id, "codex-3f2a", ["src/api.py"], lock=True)
    store.set_waiting(board.id, "codex-3f2a", "Should I rerun?")
    pr = store.post(key, "codex-3f2a", "post when seeds rebuilt", "promise")

    url = f"{base}/api/boards/{board.id}/agents/codex-3f2a/end"
    with pytest.raises(urllib.error.HTTPError) as e:          # no header: refused
        post(url)
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:          # another site: refused
        post(url, {"X-Huddlehut": "1", "Origin": "https://evil.example"})
    assert e.value.code == 403

    assert post(url, {"X-Huddlehut": "1"}) == {"ok": True}
    p = store.presence(board.id)["codex-3f2a"]
    assert p["state"] == "left" and p["waiting"] is None
    assert store.claims(board.id) == []
    last = store.all_messages(board.id)[-1]
    assert last.kind == "blocker" and last.author == "user"
    assert "acorn's session was ended by the user" in last.content and f"#{pr.id}" in last.content

    with pytest.raises(urllib.error.HTTPError) as e:
        post(f"{base}/api/boards/{board.id}/agents/nobody-0000/end", {"X-Huddlehut": "1"})
    assert e.value.code == 404


def test_close_board_from_viewer(served, monkeypatch):
    store, base = served
    started = []
    monkeypatch.setattr("huddlehut.viewer.distill_in_background", lambda url, bid: started.append(bid))
    board, key = store.create_board("stale", "p", "a")
    store.claim(board.id, "a", ["src/x.py"])
    store.set_waiting(board.id, "a", "Should I go on?")
    url = f"{base}/api/boards/{board.id}/close"
    with pytest.raises(urllib.error.HTTPError) as e:
        post(url)
    assert e.value.code == 403
    req = urllib.request.Request(url, data=json.dumps({"outcome": "abandoned; moved to v2"}).encode(), method="POST",
                                 headers={"X-Huddlehut": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read()) == {"ok": True}
    b = store.get_board(board.id)
    assert b.status == "closed" and b.closed_by == "user" and b.outcome == "abandoned; moved to v2"
    assert store.claims(board.id) == [] and store.presence(board.id)["a"]["waiting"] is None
    assert started == [board.id]                                    # lessons saved in the background
    with pytest.raises(urllib.error.HTTPError) as e:                # already closed
        post(url, {"X-Huddlehut": "1"})
    assert e.value.code == 404


def test_sessions_idle_for_days_are_ended(store):
    import time
    board, key = store.create_board("b", "p", "a")
    store.touch(board.id, "old-agent")
    store.touch(board.id, "fresh-agent")
    store.db.execute("UPDATE presence SET seen_at=? WHERE agent='old-agent'", (time.time() - 4 * 86400,))
    assert store.end_stale_sessions() == [(board.id, "old-agent")]
    p = store.presence(board.id)
    assert p["old-agent"]["state"] == "left" and p["fresh-agent"]["state"] == "active"
    assert "timed out after 3 days without activity" in store.all_messages(board.id)[-1].content


def test_answering_an_ask_stops_it_waiting_on_the_user(store, monkeypatch):
    from huddlehut import wake_service
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    board, key = store.create_board("b", "p", "codex-aaaa")
    store.set_nickname(board.id, "codex-aaaa", "lark")
    store.set_nickname(board.id, "codex-bbbb", "pippin")
    a = store.post(key, "codex-aaaa", "@user run Gate A now?", "question")
    b = store.post(key, "codex-bbbb", "@user confirm Gate A?", "question")
    v = Viewer(store)
    assert {w["id"] for w in v.board(board.id)["waiting"]} == {a.id, b.id}

    v.post(board.id, "yes, run it", reply_to=a.id)          # answered here
    v.post(board.id, "done: answered elsewhere", reply_to=b.id)   # answered through another agent
    assert v.board(board.id)["waiting"] == []
    msgs = store.all_messages(board.id)
    assert msgs[-2].content == "@lark yes, run it" and msgs[-2].reply_to == a.id and msgs[-2].kind == "answer"
    assert msgs[-2].delivery == "action" and msgs[-2].target == "codex-aaaa"
    assert msgs[-1].content.startswith("@pippin ")
    with pytest.raises(BoardError):
        v.post(board.id, "hi", reply_to=9999)
    other, _ = store.create_board("other", "p", "codex-aaaa")
    with pytest.raises(BoardError):
        v.post(other.id, "hi", reply_to=a.id)


def test_old_questions_and_new_pings_survive_the_stream_limit(store):
    agent = "codex-aaaa"
    board, _ = store.create_board("parser", "repo", agent)
    store.set_nickname(board.id, agent, "lark")
    root = store.post_to(board, agent, "Check the lexer")
    ask = store.post_to(board, agent, "@user review?", "question", reply_to=root.id)
    approval = store.post_to(board, agent, "Approve the release?", "approval")
    for _ in range(500):
        store.post_to(board, "codex-bbbb", "@otter review the build")
    ping = store.post_to(board, "codex-bbbb", "@lark check the lexer")
    viewer = Viewer(store)
    data = viewer.board(board.id)
    assert data["message_count"] == 504 and len(data["stream"]) == 500
    assert data["stream"][-1]["id"] == ping.id
    assert {(w["id"], w["source"]) for w in data["waiting"]} == {(ask.id, "board"), (approval.id, "approval")}
    assert next(w for w in data["waiting"] if w["id"] == ask.id)["reply_snippet"] == root.content
    assert data["agents"][agent]["reach"]["waiting"] == 1

    result = viewer.post(board.id, "marked answered", reply_to=ask.id, delivery="fyi")
    reply = store.get_message(result["id"])
    assert reply.delivery == "fyi" and reply.target is None and reply.reply_to == ask.id
    assert [w["id"] for w in viewer.board(board.id)["waiting"]] == [approval.id]
    assert reply not in store.unread(board.id, agent, active_only=True, limit=None)


def test_broadcast_does_not_answer_any_open_question(store, monkeypatch):
    from huddlehut import wake_service
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    board, key = store.create_board("b", "p", "codex-aaaa")
    store.set_nickname(board.id, "codex-aaaa", "lark")
    q1 = store.post(key, "codex-aaaa", "@user run Gate A?", "question")
    q2 = store.post(key, "codex-bbbb", "@lark which packet?", "question")   # agent to agent counts too
    bl = store.post(key, "codex-bbbb", "browser down", "blocker")
    v = Viewer(store)

    v.post(board.id, "status please")              # no typed @all: answers nothing
    assert {m.id for m in store.open_items(board.id)} == {q1.id, q2.id, bl.id}

    v.post(board.id, "@all")
    v.post(board.id, "@all all confirmations are go")
    assert {m.id for m in store.open_items(board.id)} == {q1.id, q2.id, bl.id}
    assert [w["id"] for w in v.board(board.id)["waiting"]] == [q1.id]
    v.post(board.id, "yes", reply_to=q1.id)
    assert {m.id for m in store.open_items(board.id)} == {q2.id, bl.id}
    assert v.board(board.id)["waiting"] == []


def test_the_user_can_answer_or_clear_a_session_waiting_on_them(store, monkeypatch):
    from huddlehut import wake_service
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    board, key = store.create_board("b", "p", "codex-aaaa")
    store.set_nickname(board.id, "codex-aaaa", "pippin")
    store.set_nickname(board.id, "codex-bbbb", "lark")
    store.set_waiting(board.id, "codex-aaaa", "May I install pytest 9.2.0 once with pip --user?")
    store.set_waiting(board.id, "codex-bbbb", "Should I rerun the gate?")
    v = Viewer(store)
    assert {w["author"] for w in v.board(board.id)["waiting"] if w["source"] == "session"} == {"codex-aaaa", "codex-bbbb"}

    v.answer_session(board.id, "codex-aaaa", "yes, once, then clean up")       # answered here: posted to it
    v.answer_session(board.id, "codex-bbbb", "")                              # answered elsewhere: just cleared
    assert v.board(board.id)["waiting"] == []
    last = store.all_messages(board.id)[-1]
    assert (last.author, last.kind, last.content) == ("user", "answer", "@pippin yes, once, then clean up")
    assert len(store.all_messages(board.id)) == 1
    table = "| Scope | Action |\n|---|---|\n| Docs | Review |"
    v.answer_session(board.id, "codex-aaaa", table)
    reply = v.board(board.id)["stream"][-1]
    assert reply["content"] == "@pippin\n\n" + table
    assert "<th>Scope</th>" in reply["content_html"]
    with pytest.raises(Exception):
        v.answer_session(board.id, "codex-zzzz", "hi")


def test_pings_reach_waiting_agents_and_preserve_their_cards(store, monkeypatch):
    from huddlehut.mentions import wake_requests
    from huddlehut import wake_service
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    board, key = store.create_board("b", "p", "codex-aaaa")
    for agent, nick in (("codex-aaaa", "pippin"), ("codex-bbbb", "lark"), ("codex-cccc", "sage")):
        store.set_nickname(board.id, agent, nick)
        store.set_waiting(board.id, agent, "May I go ahead?")
    v = Viewer(store)
    named = v.post(board.id, "@pippin")
    everyone = v.post(board.id, "@all")
    for agent in ("codex-aaaa", "codex-bbbb", "codex-cccc"):
        wakes = wake_requests(store, {"me": agent, "board": board.id}, waiting=True)
        assert [m.id for m in wakes] == ([named["id"]] if agent == "codex-aaaa" else []) + [everyone["id"]]
    v.post(board.id, "quick status check")
    v.post(board.id, "@all all confirmations are go")
    assert len(v.board(board.id)["waiting"]) == 3
    v.answer_session(board.id, "codex-aaaa", "yes")
    assert {w["author"] for w in v.board(board.id)["waiting"]} == {"codex-bbbb", "codex-cccc"}
