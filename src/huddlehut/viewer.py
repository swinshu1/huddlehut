"""A local web viewer for boards, posts, and saved lessons.

    huddlehut view            # opens http://127.0.0.1:6767

Binds to localhost and reads whichever database the boards use.
"""

from __future__ import annotations

import hashlib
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
from .tasks import availability
from .mentions import composer_mentions, mention_names, names_agents, tags
from .post_markdown import has_structured_markdown, question_choices, render_post
from . import pairing, wake_service
from .sharing import board_page
from .sharing_service import SharingClient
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
    deletion = json.loads(m.goal_deletion) if m.goal_deletion else None
    return {"id": m.id, "author": m.author, "name": names.get(m.author) or short_id(m.author),
            **({"approval_status": m.approval_status} if m.kind == "approval" else {}),
            **({"deletion": {k: deletion[k] for k in ("goals", "agents", "unlink")}} if deletion else {}),
            "kind": m.kind, "delivery": m.delivery, "target": m.target, **_body(m.content), "at": m.created_at,
            "parent_id": m.parent_id or m.reply_to, "reply_to": m.reply_to,
            "reply_snippet": snippets.get(m.reply_to) if m.reply_to else None}


def _feed(store, board_id, messages, names, open_ids):
    """One row per discussion, ordered by the newest post. Leave full replies for the thread view."""
    summaries = store.thread_summaries(board_id, messages)
    rows = {}
    for m in messages:
        mid = m.thread_id or m.id
        rows.pop(mid, None)
        rows[mid] = summaries[mid]["root"] if mid in summaries else m
    feed = []
    for mid, m in rows.items():
        item = dict(_msg(m, {}, names), open=mid in open_ids)
        if info := summaries.get(mid):
            last = info["latest"]
            item["replies"] = info["total"]
            item["latest"] = {"author": last.author, "name": names.get(last.author), "at": last.created_at,
                              "content": " ".join(last.content.split())[:140]}
        # Older versions saved one copy per coordinator. Preserve references to every original ID.
        prev = feed[-1] if feed else None
        if (prev and m.author == prev["author"] == "huddlehut" and m.target and prev["target"]
                and m.target != prev["target"] and m.content == prev["content"] and m.created_at - prev["at"] < 1
                and not item.get("replies") and not prev.get("replies")):
            prev.setdefault("copies", []).append(m.id)
            prev.setdefault("recipients", [prev["target"]]).append(m.target)
        else:
            feed.append(item)
    return feed


def _goal_snapshot(tasks):
    """Bind each confirmation to the affected milestones, independent of other board traffic."""
    def version(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    children = {}
    for mid, m in tasks.items.items():
        for dep in m["depends_on"]:
            children.setdefault(dep, []).append((mid, m["state"], m["started_by"], m["revision"]))
    versions = {mid: version((m, children.get(mid))) for mid, m in tasks.items.items()}
    ids = [mid for mid, m in tasks.items.items() if m["done_at"] is None and not m["started_by"]]
    if not ids:
        return versions, None
    unlink = tasks.dependents(set(ids))
    return versions, {"ids": ids, "unlink": unlink, "version": version([versions[i] for i in ids + unlink])}


class Viewer:
    """JSON for the page. One Store, guarded by a lock (the HTTP server is threaded)."""

    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.Lock()
        self.sharing = SharingClient(store)

    def boards(self) -> list[dict]:
        with self.lock:
            sweep_stale_sessions(self.store)  # sessions silent for 3+ days are ended
            stats = self.store.board_stats(time.time() - IDLE_AFTER)
            online = self.sharing.statuses()
            for bid, board in stats.items():
                board["online"] = board["status"] == "open" and bid in online
        return sorted(stats.values(), key=lambda b: (b["status"] != "open", -b["last_at"]))

    def board(self, board_id: str, limit: int = 500, *, threads=False, thread=None, task=None, before=0) -> dict:
        """One stream (newest last; the page reverses it) plus what's waiting on the user."""
        with self.lock:
            s = self.store
            b = s.get_board(board_id)
            seen = s.presence(b.id)
            claims = s.claims(b.id)
            names = {a: p["nickname"] or short_id(a) for a, p in seen.items()}
            names[USER] = s.user_name()
            topic = None
            if thread is not None or task is not None:
                root = s.discussion_id(b.id, task=task, thread=thread)
                page = s.thread(b.id, root, before=before) if root else None
                if thread and thread != root and not before and page["more"] and thread < page["replies"][0].id:
                    before = thread + 1
                    page = s.thread(b.id, root, before=before)
                msgs = [page["root"], *page["replies"]] if page else []
                total = page["total"] + 1 if page else 0
                topic = {"id": root, "task": task, "more": bool(page and page["more"]), "before": before}
            else:
                msgs, total = s.recent_messages(b.id, limit)
            opened = s.open_items(b.id)
            grouped = threads and not topic
            snippets = s.snippets({m.reply_to for m in (opened if grouped else msgs + opened) if m.reply_to})
            open_ids = {(m.thread_id or m.id) if grouped else m.id for m in opened}
            asks_user = _asks_user(names[USER])
            files: dict[str, list[dict]] = {}
            for c in claims:
                files.setdefault(c["agent"], []).append({"path": c["path"], "locked": bool(c.get("locked"))})
            reachable = reach(s, b.id, presence=seen) if b.status == "open" else {}
            tasks = s._tasks(b.id)
            milestones = list(tasks.items.values())
            versions, clearable = _goal_snapshot(tasks)
            pending = {m.author for m in opened if m.kind == "approval"}
            capacity = availability(s, b.id, seen, milestones, pending, reachable)
            agents = {a: {"name": names.get(a) or short_id(a), "model": short_model(p.get("model")),
                          "availability": capacity[a],
                          "tag": "" if b.status == "open" and capacity[a] == "free" else presence_tag(p).strip(" ()"),
                          "state": p["state"], "seen_at": p["seen_at"],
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
            for item in waiting:
                session = item["source"] == "session"
                if session or item["kind"] == "question":
                    if parsed := question_choices(item["content"], session=session):
                        prompt, item["choices"] = parsed
                        item["prompt"] = _body(prompt)
            stream = (_feed(s, b.id, msgs, names, open_ids) if grouped else
                      [dict(_msg(m, snippets, names), open=m.id in open_ids) for m in msgs])
            histories = s.milestone_histories(b.id)
            online = self.sharing.status(b.id) if b.status == "open" else None
            recipients = {names[USER]}
            for agent, member in seen.items():
                if agent != USER and member["state"] == "active":
                    recipients.add(names[agent])
                    recipients.update(mention_names(agent, seen))
            if online:
                recipients.update(m["nickname"] for m in online["members"])
            return {
                "board": {"id": b.id, "name": b.name, "project": b.project, "goal": b.goal, "status": b.status,
                          "online": online,
                          "created_at": b.created_at, "closed_at": b.closed_at, "outcome": b.outcome},
                "mentionNames": composer_mentions(recipients),
                "agents": agents,
                "waiting": sorted(waiting, key=lambda w: w["at"] or 0, reverse=True),
                "stream": stream,
                "topic": topic, "older": 0 if topic else total - len(msgs),
                "clearable": clearable if b.status == "open" else None,
                "milestones": [{**m, "version": versions[m["id"]], "done": bool(m["done_at"]), "history": histories.get(m["id"], []),
                                "done_by_name": names.get(m["done_by"]) or m["done_by"]}
                               for m in milestones],
                "message_count": total,
                "coordinators": s.coordinators(b.id),
                "lessons": len(s.list_memories(board_id=b.id)),
            }

    def invite(self, board_id: str) -> dict:
        with self.lock:
            return {"code": pairing.invite(self.store, board_id)}

    def create_board(self, name: str, project: str, goal: str) -> dict:
        if not name.strip() or len(name) > 80 or len(project) > 160 or len(goal) > 1000:
            raise BoardError("Enter a board name of up to 80 characters.")
        with self.lock:
            board, _ = self.store.create_board(name, project.strip() or name, USER, goal)
            return {"id": board.id}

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

    def post(self, board_id: str, content: str, reply_to: int | None = None, delivery: str = "auto", *,
             thread=None, task=None) -> dict:
        """Untagged board posts go to @all. Free agents need an individual mention.
        A bare ping asks the named agents to look at the board.
        With reply_to, it answers that post: addressed to its author, and the ask stops waiting on the user."""
        if not content.strip():
            raise BoardError("say something first")
        if not has_structured_markdown(content):
            content = content.strip()
        with self.lock:
            b = self._open_board(board_id)
            if reply_to is not None:
                if thread is not None or task is not None:
                    raise BoardError("answer a request or add a comment, separately")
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
            recipients = tags(content)
            to_all = delivery in ("auto", "action") and "all" in recipients
            sharing = self.sharing.status(b.id) if recipients else None
            online = sharing and any(m["nickname"].lower() in recipients for m in sharing["members"])
            # Online names are scoped to the viewer and cannot be resolved by the local store.
            if online and not names_agents(self.store, b.id, content) and delivery == "action":
                delivery = "auto"
            if delivery == "auto" and not online and not names_agents(self.store, b.id, content):
                if thread is not None or task is not None:
                    delivery = "update"
                else:
                    content = _addressed(content, "all")
            elif delivery in ("auto", "action") and PING_ONLY.fullmatch(content):
                content += " take a look at the board"
            m = self.store.post_to(b, USER, content, kind="question" if content.rstrip().endswith("?") else "note",
                                   delivery="action" if to_all else delivery, thread=thread, task=task)
        if delivery in ("auto", "action"):
            wake_service.ensure()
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

    def set_goal(self, board_id: str, goal: str, previous: str | None = None) -> dict:
        goal = " ".join(goal.split())[:1000]
        with self.lock, self.store._edit_board(board_id):
            b = self._open_board(board_id)
            if previous is not None and previous != b.goal:
                raise BoardError("the board goal changed. review the current goal first")
            if goal == b.goal:
                return {"ok": True}
            self.store.set_goal(b.id, goal, by=USER)
        wake_service.ensure()
        return {"ok": True}

    def withdraw_agent_goal(self, board_id: str, agent: str, goal_id: int) -> dict:
        with self.lock:
            self.store.agent_goal(board_id, USER, agent, "", goal_id)
        wake_service.ensure()
        return {"ok": True}

    def add_milestone(self, board_id: str, text: str, *, owner=None, reviewer=None, depends_on=None) -> dict:
        with self.lock:
            b = self._open_board(board_id)
            m = self.store.add_milestone(b.id, text, USER, owner=owner, reviewer=reviewer, depends_on=depends_on)
            if not m["owner"]:
                self.store.post_to(b, USER, f"milestone added: {m['text']}", kind="note", delivery="update")
        wake_service.ensure()
        return {"ok": True, "id": m["id"]}

    def clear_milestones(self, board_id: str, version: str) -> dict:
        with self.lock, self.store._edit_tasks(board_id) as tasks:
            _, batch = _goal_snapshot(tasks)
            if not batch or batch["version"] != version:
                raise BoardError("goals changed. review the list again before clearing")
            tasks.delete(set(batch["ids"]), batch["unlink"])
        wake_service.ensure()
        return {"ok": True}

    def update_milestone(self, board_id: str, mid: int, **fields) -> dict:
        with self.lock, self.store._edit_tasks(board_id) as tasks:
            m = tasks.get(mid)
            if "override" in fields or "version" in fields:
                versions, _ = _goal_snapshot(tasks)
                if fields.get("override", fields.get("version")) != versions[mid]:
                    raise BoardError("milestone changed. review it again before confirming")
            if fields.keys() <= {"delete", "unlink", "version"} and fields.get("delete") is True:
                tasks.delete({mid}, fields.get("unlink", []))
            elif fields.keys() == {"done", "override"} and type(fields["done"]) is bool:
                done = fields["done"]
                if done == (m["done_at"] is not None):
                    raise BoardError("milestone already in that state")
                tasks.set_done(mid, USER, done, override=True)
                action = "marked done" if done else "reopened"
                self.store.post_to(board_id, USER, f"m{mid} {action} by user override: {m['text']}",
                                   kind="decision", delivery="update")
            elif fields.keys() == {"done"} and type(fields["done"]) is bool:
                done = fields["done"]
                if done != bool(m["done_at"]):
                    tasks.set_done(mid, USER, done)
                    self.store.post_to(board_id, USER, f"milestone {'done' if done else 'reopened'}: {m['text']}",
                                       kind="result" if done else "note", delivery="update")
            elif fields.keys() in ({"evidence"}, {"evidence", "revision"}):
                tasks.submit(mid, USER, **fields)
            elif fields.keys() == {"approve", "feedback", "revision"}:
                tasks.review(mid, USER, **fields)
            elif fields and fields.keys() <= {"owner", "reviewer", "depends_on"}:
                tasks.configure(mid, USER, **fields)
            else:
                raise TypeError("expected one milestone action")
        wake_service.ensure()
        return {"ok": True}

    def close_board(self, board_id: str, outcome: str = "") -> dict:
        with self.lock:
            board = self.store.close_board_by_id(board_id, "user", outcome[:1000])
        self.sharing.change(board.id, "stop")
        distill_in_background(self.store.url, board.id)  # lessons, as when an agent closes it
        return {"ok": True}

    def answer_session(self, board_id: str, agent: str, content: str, waiting_at: float | None = None) -> dict:
        """The user answers a session that's waiting on them (it asked in its own chat). An answer is posted
        to it on the board as an @mention, which wakes it; either way its card clears."""
        if not has_structured_markdown(content):
            content = " ".join(content.split())
        with self.lock, self.store.db.tx():
            b = self._open_board(board_id)
            if agent not in self.store.presence(b.id):
                raise BoardError(f"no agent {agent} on this board")
            self.store.set_waiting(b.id, agent, None, waiting_at=waiting_at)
            mid = None
            if content:
                name = self.store.labels(b.id).get(agent) or agent
                mid = self.store.post_to(b, USER, _addressed(content, name), "answer", delivery="action", target=agent).id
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
    page = board_page("viewer.html")
    graph_page = resources.files("huddlehut").joinpath("graph.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # keep the terminal quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str, etag=None) -> None:
            self.send_response(code)
            self.send_header("X-Frame-Options", "DENY")
            if etag:
                self.send_header("ETag", etag)
            self.send_header("Content-Type", ctype)
            if code != 304:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def _loopback(self):
            host, port = self.server.server_address[:2]
            return (host == "127.0.0.1" and self.client_address[0] == host
                    and self.headers.get("Host") in {f"{host}:{port}", f"localhost:{port}"})

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            if self.headers.get("X-Huddlehut") != "1" or (origin and origin.split("://", 1)[-1] != host):
                self._json({"error": "forbidden"}, 403)
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= 10_000:
                    raise ValueError
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if not isinstance(body, dict):
                    raise ValueError
                match parts:
                    case ["api", "boards"]:
                        self._json(viewer.create_board(str(body.get("name") or ""), str(body.get("project") or ""),
                                                       str(body.get("goal") or "")))
                    case ["api", "boards", b, "online"]:
                        if not self._loopback() or origin != f"http://{host}":
                            return self._json({"error": "Open the local viewer on this computer."}, 403)
                        self._json(viewer.sharing.change(b, body.get("action"), body.get("id")))
                    case ["api", "me"]:
                        self._json(viewer.set_me(str(body.get("name") or "")))
                    case ["api", "boards", b, "agents", agent, "answer"]:
                        stamp = body.get("waiting_at")
                        self._json(viewer.answer_session(b, agent, str(body.get("content") or ""),
                                                         float(stamp) if stamp is not None else None))
                    case ["api", "boards", b, "agents", agent, "end"]:
                        self._json(viewer.end_session(b, agent))
                    case ["api", "boards", b, "agents", agent, "goal"]:
                        if not isinstance(body, dict) or body.keys() != {"goal_id"}:
                            raise TypeError("expected a goal ID")
                        self._json(viewer.withdraw_agent_goal(b, agent, body["goal_id"]))
                    case ["api", "boards", b, "coordinators"]:
                        self._json(viewer.set_coordinators(b, body))
                    case ["api", "boards", b, "invite"]:
                        self._json(viewer.invite(b))
                    case ["api", "boards", b, "decide"] if isinstance(body.get("approved"), bool):
                        self._json(viewer.decide(b, int(body["id"]), body["approved"], str(body.get("note") or "")))
                    case ["api", "boards", b, "post"]:
                        self._json(viewer.post(b, str(body.get("content") or ""),
                                               int(body["reply_to"]) if body.get("reply_to") is not None else None,
                                               body.get("delivery", "auto"), thread=body.get("thread"), task=body.get("task")))
                    case ["api", "boards", b, "rename"]:
                        name = body["name"]
                        if not isinstance(name, str):
                            raise TypeError("name must be a string")
                        self._json(viewer.rename_board(b, name))
                    case ["api", "boards", b, "close"]:
                        self._json(viewer.close_board(b, str(body.get("outcome") or "")))
                    case ["api", "boards", b, "goal"]:
                        self._json(viewer.set_goal(b, str(body.get("goal") or ""), body.get("previous")))
                    case ["api", "boards", b, "milestones"]:
                        self._json(viewer.add_milestone(b, **body))
                    case ["api", "boards", b, "milestones", "clear"]:
                        self._json(viewer.clear_milestones(b, **body))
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
                    self._send(200, page, "text/html; charset=utf-8")
                elif url.path == "/api/boards":
                    self._json(viewer.boards())
                elif url.path == "/api/me":
                    self._json(viewer.me())
                elif url.path in ("/3d", "/3d.html"):
                    self._send(200, graph_page, "text/html; charset=utf-8")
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
                    params = {k: int(q[k]) for k in ("thread", "task", "before") if k in q}
                    data = viewer.board(url.path.rsplit("/", 1)[-1], threads=q.get("threads") == "1", **params)
                    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
                    tag = '"' + hashlib.sha256(body).hexdigest() + '"'
                    unchanged = self.headers.get("If-None-Match") == tag
                    self._send(304 if unchanged else 200, b"" if unchanged else body, "application/json", tag)
                elif url.path == "/api/memory":
                    self._json(viewer.memory(q.get("q", ""), q.get("project", "")))
                else:
                    self._json({"error": "not found"}, 404)
            except ValueError:
                self._json({"error": "invalid message or task ID"}, 400)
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
