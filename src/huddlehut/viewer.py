"""A local web viewer for boards, posts, and saved lessons.

    huddlehut view            # opens http://127.0.0.1:6767

Binds to localhost and reads whichever database the boards use.
"""

from __future__ import annotations

import json
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from importlib import resources
from urllib.parse import parse_qs, urlparse

from .compact import presence_tag
from .graph import board_graph
from .reach import reach
from .mentions import names_agents, tags
from .post_markdown import has_structured_markdown, render_post
from . import pairing, wake_service
from .service import distill_in_background, sweep_stale_sessions
from .usage import board_usage, capture_links
from .store import IDLE_AFTER, MAX_POST_CHARS, USER, BoardError, Message, Store, short_id, short_model


PING_ONLY = re.compile(r"(?:@[\w-]+[\s,]*)+")


def _asks_user(name: str):
    """Matches posts addressed to the user: @user, @human, or @ their name."""
    names = "|".join(re.escape(n) for n in {"user", "human", name})
    return re.compile(rf"(?<![\w-])@(?:{names})(?![\w-])", re.I)


def _body(content: str) -> dict:
    html = render_post(content)
    return {"content": content, "content_html": html} if html is not None else {"content": content}


def _addressed(content: str, name: str) -> str:
    html = render_post(content)
    # A leading reference definition can precede the first visible paragraph.
    separator = "\n\n" if html and ("\n" in content or not html.startswith("<p>")) else " "
    return f"@{name}{separator}{content}"


def _msg(m: Message, snippets: dict[int, str], names: dict[str, str]) -> dict:
    return {"id": m.id, "author": m.author, "name": names.get(m.author) or short_id(m.author),
            "kind": m.kind, "delivery": m.delivery, "target": m.target, **_body(m.content), "at": m.created_at,
            "reply_to": m.reply_to, "reply_snippet": snippets.get(m.reply_to) if m.reply_to else None}


class Viewer:
    """JSON for the page. One Store, guarded by a lock (the HTTP server is threaded)."""

    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.Lock()

    def boards(self) -> list[dict]:
        with self.lock:
            sweep_stale_sessions(self.store)  # sessions silent for 3+ days are ended
            stats = self.store.board_stats()
            now, out = time.time(), []
            for b in self.store.list_boards(status=None):
                seen = self.store.presence(b.id)
                active = [a for a, p in seen.items() if p["state"] == "active" and now - p["seen_at"] <= IDLE_AFTER]
                st = stats.get(b.id, {})
                out.append({"id": b.id, "name": b.name, "project": b.project, "goal": b.goal, "status": b.status,
                            "created_at": b.created_at, "closed_at": b.closed_at, "messages": st.get("messages", 0),
                            "last_at": st.get("last_at") or b.created_at, "active_agents": len(active),
                            "agents": len(seen)})
        return sorted(out, key=lambda b: (b["status"] != "open", -b["last_at"]))

    def board(self, board_id: str, limit: int = 500, *, pairing_requests: bool = False) -> dict:
        """One stream (newest last; the page reverses it) plus what's waiting on the user."""
        with self.lock:
            s = self.store
            b = s.get_board(board_id)
            seen = s.presence(b.id)
            names = s.labels(b.id)
            msgs, total = s.recent_messages(b.id, limit)
            opened = s.open_items(b.id)
            snippets = s.snippets({m.reply_to for m in msgs + opened if m.reply_to})
            open_ids = {m.id for m in opened}
            asks_user = _asks_user(s.user_name())
            files: dict[str, list[dict]] = {}
            for c in s.claims(b.id):
                files.setdefault(c["agent"], []).append({"path": c["path"], "locked": bool(c.get("locked"))})
            reachable = reach(s, b.id) if b.status == "open" else {}
            agents = {a: {"name": names.get(a) or short_id(a), "model": short_model(p.get("model")),
                          "tag": presence_tag(p).strip(" ()"), "state": p["state"], "seen_at": p["seen_at"],
                          "objective": p.get("objective"), "goal_notice": p.get("goal_notice"),
                          "goal_read_at": p.get("goal_read_at"),
                          "files": files.get(a, []), "reach": reachable.get(a)} for a, p in seen.items()}
            # waiting on the user: sessions whose last reply asked them something, and open @user posts
            waiting = [{"author": a, "name": names.get(a) or short_id(a), **_body(p["waiting"]),
                        "at": p["waiting_at"], "source": "session"}
                       for a, p in seen.items() if p.get("waiting") and p["state"] == "active"]
            waiting += [dict(_msg(m, snippets, names), source="approval" if m.kind == "approval" else "board")
                        for m in opened if m.kind == "approval" or (m.delivery != "fyi" and asks_user.search(m.content))]
            if b.status != "open":
                waiting = []  # a closed board has nothing left to answer
            stream = []
            for m in msgs:
                d = _msg(m, snippets, names)
                d["open"] = m.id in open_ids
                stream.append(d)
            histories = s.milestone_histories(b.id)
            return {
                "board": {"id": b.id, "name": b.name, "project": b.project, "goal": b.goal, "status": b.status,
                          "created_at": b.created_at, "closed_at": b.closed_at, "outcome": b.outcome},
                "agents": agents,
                "waiting": sorted(waiting, key=lambda w: w["at"] or 0, reverse=True),
                "stream": stream,
                "milestones": [{**m, "done": bool(m["done_at"]), "history": histories.get(m["id"], []),
                                "done_by_name": names.get(m["done_by"]) or m["done_by"]}
                               for m in s.milestones(b.id)],
                "message_count": total,
                "pairings": pairing.pending(s) if pairing_requests and b.status == "open" else [],
                "coordinators": s.coordinators(b.id),
                "lessons": len(s.list_memories(board_id=b.id)),
            }

    def invite(self, board_id: str) -> dict:
        with self.lock:
            return {"code": pairing.invite(self.store, board_id)}

    def pair(self, board_id: str, code: str) -> dict:
        if not isinstance(code, str):
            raise TypeError("expected a matching label")
        with self.lock:
            pairing.approve(self.store, board_id, code)
        return {"ok": True}

    def rename_board(self, board_id: str, name: str) -> dict:
        with self.lock:
            board = self.store.rename_board(board_id, name)
        return {"ok": True, "name": board.name}

    # ---- the board's goal: the user sets it and its milestones; changes show in the stream -------------

    def _open_board(self, board_id: str):
        b = self.store.get_board(board_id)
        if b.status != "open":
            raise BoardError("this board is closed; reopen it first")
        return b

    def post(self, board_id: str, content: str, reply_to: int | None = None, delivery: str = "auto") -> dict:
        """The user says something on the board. It's for everyone (posted as @all, which wakes every agent)
        unless it @-names agents, and then it's for them. A bare ping asks them to look at the board.
        With reply_to, it answers that post: addressed to its author, and the ask stops waiting on the user."""
        if not content.strip():
            raise BoardError("say something first")
        if not has_structured_markdown(content):
            content = content.strip()
        with self.lock:
            b = self._open_board(board_id)
            if reply_to is not None:
                asked = self.store.get_message(reply_to)
                if asked.board_id != b.id:
                    raise BoardError(f"no message #{reply_to} on this board")
                if asked.kind == "approval":
                    raise BoardError(f"#{reply_to} is an approval request: approve or deny it")
                # The asker owns the reply even if its text mentions another teammate.
                target = asked.author if asked.author != USER and delivery in ("auto", "action") else None
                if target and not names_agents(self.store, b.id, content):
                    content = _addressed(content, self.store.labels(b.id).get(target) or target)
                m = self.store.post_to(b, USER, content, kind="answer", reply_to=reply_to,
                                       delivery="action" if target else delivery, target=target)
                if delivery in ("auto", "action"):
                    wake_service.ensure()
                return {"ok": True, "id": m.id}
            # Addressing controls delivery. Only a card action resolves a specific request.
            to_all = delivery in ("auto", "action") and "all" in tags(content)
            if delivery == "auto" and not names_agents(self.store, b.id, content):
                content = _addressed(content, "all")
            elif delivery in ("auto", "action") and PING_ONLY.fullmatch(content):
                content += " take a look at the board"
            m = self.store.post_to(b, USER, content, kind="question" if content.rstrip().endswith("?") else "note",
                                   delivery="action" if to_all else delivery)
        wake_service.ensure()  # idle Codex agents get woken by it
        return {"ok": True, "id": m.id}

    def set_coordinators(self, board_id: str, body: dict) -> dict:
        if not isinstance(body, dict) or body.keys() not in ({"agents"}, {"agents", "previous"}, {"agent", "enabled"}):
            raise TypeError("expected a coordinator list or toggle")
        with self.lock:
            self.store.set_coordinators(board_id, **body)
        wake_service.ensure()
        return {"ok": True}

    def decide(self, board_id: str, mid: int, approved: bool, note: str) -> dict:
        with self.lock:
            message = self.store.decide(board_id, mid, approved, note)
        wake_service.ensure()
        return {"ok": True, "result": message.id}

    def set_goal(self, board_id: str, goal: str) -> dict:
        goal = " ".join(goal.split())[:1000]
        with self.lock:
            b = self._open_board(board_id)
            if goal != b.goal:
                self.store.set_goal(b.id, goal)
                # @all wakes every agent on the board: a new goal changes what they should be doing
                text = f"@all new goal: {goal}" if goal else "@all goal cleared"
                self.store.post_to(b, "user", text[:MAX_POST_CHARS], kind="decision")
        return {"ok": True}

    def add_milestone(self, board_id: str, text: str, *, owner=None, reviewer=None, depends_on=None) -> dict:
        with self.lock:
            b = self._open_board(board_id)
            m = self.store.add_milestone(b.id, text, USER, owner=owner, reviewer=reviewer, depends_on=depends_on)
            if not m["owner"]:
                self.store.post_to(b, USER, f"milestone added: {m['text']}", kind="note", delivery="update")
        wake_service.ensure()
        return {"ok": True, "id": m["id"]}

    def update_milestone(self, board_id: str, mid: int, **fields) -> dict:
        with self.lock:
            b = self._open_board(board_id)
            m = self.store._milestone(b.id, mid)
            if fields.keys() == {"delete"} and fields["delete"] is True:
                self.store.delete_milestone(b.id, mid)
            elif fields.keys() == {"done"} and type(fields["done"]) is bool:
                done = fields["done"]
                if done != bool(m["done_at"]):
                    self.store.set_milestone_done(b.id, mid, USER, done=done)
                    self.store.post_to(b, USER, f"milestone {'done' if done else 'reopened'}: {m['text']}",
                                       kind="result" if done else "note", delivery="update")
            elif fields.keys() in ({"evidence"}, {"evidence", "revision"}):
                self.store.submit_milestone(b.id, mid, USER, **fields)
            elif fields.keys() == {"approve", "feedback", "revision"}:
                self.store.review_milestone(b.id, mid, USER, **fields)
            elif fields and fields.keys() <= {"owner", "reviewer", "depends_on"}:
                self.store.configure_milestone(b.id, mid, USER, **fields)
            else:
                raise TypeError("expected one milestone action")
        wake_service.ensure()
        return {"ok": True}

    def close_board(self, board_id: str, outcome: str = "") -> dict:
        with self.lock:
            board = self.store.close_board_by_id(board_id, "user", outcome[:1000])
        distill_in_background(self.store.url, board.id)  # lessons, as when an agent closes it
        return {"ok": True}

    def answer_session(self, board_id: str, agent: str, content: str) -> dict:
        """The user answers a session that's waiting on them (it asked in its own chat). An answer is posted
        to it on the board as an @mention, which wakes it; either way its card clears."""
        if not has_structured_markdown(content):
            content = " ".join(content.split())
        with self.lock:
            b = self._open_board(board_id)
            if agent not in self.store.presence(b.id):
                raise BoardError(f"no agent {agent} on this board")
            mid = None
            if content:
                name = self.store.labels(b.id).get(agent) or agent
                mid = self.store.post_to(b, USER, _addressed(content, name), "answer", delivery="action", target=agent).id
            self.store.set_waiting(b.id, agent, None)
        if mid:
            wake_service.ensure()
        return {"ok": True, "id": mid}

    def end_session(self, board_id: str, agent: str) -> dict:
        with self.lock:
            if agent not in self.store.presence(board_id) and agent not in self.store.labels(board_id):
                raise BoardError(f"no agent {agent} on this board")
            self.store.end_session(board_id, agent)
        capture_links(board_id, ending=agent)
        return {"ok": True}

    def me(self) -> dict:
        with self.lock:
            return {"name": self.store.user_name()}

    def set_me(self, name: str) -> dict:
        """The user's name, shown instead of "user" on every board."""
        with self.lock:
            return {"name": self.store.set_user_name(name)}

    def memory(self, q: str = "", project: str = "") -> dict:
        with self.lock:
            lessons = (self.store.search_memories(q, project or None, limit=100) if q.strip()
                       else self.store.list_memories(project or None))
            names = {b.id: b.name for b in self.store.list_boards(status=None)}
        for m in lessons:
            m["board_name"] = names.get(m["from_board"])
        return {"lessons": lessons, "projects": sorted({m["project"] for m in lessons})}


def make_handler(viewer: Viewer):
    # Read once at startup so the page and this server always come from the same version. (Reading it
    # per request let a newer page call actions an older running server didn't have.)
    page_bytes = resources.files("huddlehut").joinpath("viewer.html").read_bytes()
    graph_bytes = resources.files("huddlehut").joinpath("graph.html").read_bytes()

    def graph_page() -> bytes:
        return graph_bytes

    def page() -> bytes:
        return page_bytes

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # keep the terminal quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def do_POST(self) -> None:
            # The page sends a custom header, which other websites can't send to localhost without a CORS
            # preflight we never allow, so a random page can't end your sessions.
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            if self.headers.get("X-Huddlehut") != "1" or (origin and origin.split("://", 1)[-1] != host):
                self._json({"error": "forbidden"}, 403)
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                match parts:
                    case ["api", "me"]:
                        self._json(viewer.set_me(str(body.get("name") or "")))
                    case ["api", "boards", b, "agents", agent, "answer"]:
                        self._json(viewer.answer_session(b, agent, str(body.get("content") or "")))
                    case ["api", "boards", b, "agents", agent, "end"]:
                        self._json(viewer.end_session(b, agent))
                    case ["api", "boards", b, "coordinators"]:
                        self._json(viewer.set_coordinators(b, body))
                    case ["api", "boards", b, "invite"]:
                        self._json(viewer.invite(b))
                    case ["api", "boards", b, "pair"]:
                        self._json(viewer.pair(b, body["code"]))
                    case ["api", "boards", b, "decide"] if isinstance(body.get("approved"), bool):
                        self._json(viewer.decide(b, int(body["id"]), body["approved"], str(body.get("note") or "")))
                    case ["api", "boards", b, "post"]:
                        self._json(viewer.post(b, str(body.get("content") or ""),
                                               int(body["reply_to"]) if body.get("reply_to") is not None else None,
                                               body.get("delivery", "auto")))
                    case ["api", "boards", b, "rename"]:
                        name = body["name"]
                        if not isinstance(name, str):
                            raise TypeError("name must be a string")
                        self._json(viewer.rename_board(b, name))
                    case ["api", "boards", b, "close"]:
                        self._json(viewer.close_board(b, str(body.get("outcome") or "")))
                    case ["api", "boards", b, "goal"]:
                        self._json(viewer.set_goal(b, str(body.get("goal") or "")))
                    case ["api", "boards", b, "milestones"]:
                        self._json(viewer.add_milestone(b, **body))
                    case ["api", "boards", b, "milestones", mid]:
                        self._json(viewer.update_milestone(b, int(mid), **body))
                    case _:
                        self._json({"error": "this viewer doesn't know that action; it may be out of date. "
                                             "Restart huddlehut view"}, 404)
            except BoardError as e:
                self._json({"error": str(e)}, 404)
            except (ValueError, KeyError, TypeError):
                self._json({"error": "bad request"}, 400)

        def do_GET(self) -> None:
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, page(), "text/html; charset=utf-8")
                elif url.path == "/api/boards":
                    self._json(viewer.boards())
                elif url.path == "/api/me":
                    self._json(viewer.me())
                elif url.path in ("/3d", "/3d.html"):
                    self._send(200, graph_page(), "text/html; charset=utf-8")
                elif url.path.startswith("/api/boards/") and url.path.endswith("/graph"):
                    with viewer.lock:
                        self._json(board_graph(viewer.store, url.path.split("/")[3]))
                elif url.path.startswith("/api/boards/") and url.path.endswith("/usage"):
                    with viewer.lock:
                        board = viewer.store.get_board(url.path.split("/")[3])
                        members = {r["agent"]: dict(r) for r in viewer.store._all(
                            "SELECT p.agent, p.state, p.seen_at, CASE WHEN COUNT(i.client)=1 THEN MIN(i.client) END AS client"
                            " FROM presence p LEFT JOIN identities i ON i.agent=p.agent"
                            " WHERE p.board_id=? GROUP BY p.agent, p.state, p.seen_at", (board.id,))}
                    self._json({"sessions": board_usage(board.id, members)})
                elif url.path.startswith("/api/boards/"):
                    self._json(viewer.board(url.path.rsplit("/", 1)[-1], pairing_requests=q.get("pair") == "1"))
                elif url.path == "/api/memory":
                    self._json(viewer.memory(q.get("q", ""), q.get("project", "")))
                else:
                    self._json({"error": "not found"}, 404)
            except BoardError as e:
                self._json({"error": str(e)}, 404)

    return Handler


def serve(host: str = "127.0.0.1", port: int = 6767, open_browser: bool = True, store: Store | None = None):
    viewer = Viewer(store or Store())
    httpd = ThreadingHTTPServer((host, port), make_handler(viewer))
    url = f"http://{host}:{httpd.server_address[1]}"
    print(f"Huddle Hut viewer at {url} (Ctrl-C to stop)", flush=True)
    wake_service.ensure()
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
