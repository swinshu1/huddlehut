"""In-memory guest access to one local board at a time. Call while holding the viewer lock."""

import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, ValidationError

from .mentions import composer_mentions, tags
from .store import (MAX_POST_CHARS, MESSAGE_KINDS, USER, BoardError, GuestCoordinator, Store,
                    default_nickname, hash_key, short_id)

_PAGE_SIZE = 100
_INVITE_TTL = 24 * 60 * 60
# A private request can itself be nested in a public thread. Keep its whole branch local.
_PUBLIC_BRANCH = """NOT EXISTS (
    WITH RECURSIVE branch(id, parent, target, kind, author) AS (
        SELECT m.id, COALESCE(m.reply_to, m.parent_id, m.thread_id), m.target, m.kind, m.author
        UNION ALL
        SELECT p.id, COALESCE(p.reply_to, p.parent_id, p.thread_id), p.target, p.kind, p.author
        FROM messages p JOIN branch b ON p.id=b.parent AND p.id<b.id AND p.board_id=m.board_id
    )
    SELECT 1 FROM branch WHERE target IS NOT NULL OR (kind='approval' AND id<>m.id) OR author='huddlehut')"""
_SHARED = "m.kind<>'approval' AND " + _PUBLIC_BRANCH
_PENDING = "m.kind='approval' AND m.answered_by IS NULL AND " + _PUBLIC_BRANCH
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_SECRET = re.compile(
    r"(?:brd_|wk_|hutm?_|sk-|gh[pousr]_)[\w-]{8,}|#connect=[^\s]+|(?<![\w-])[\w-]{43}(?![\w-])"
    r"|(?:bearer\s+|(?:api[_-]?key|password|token)\s*[:=]\s*)[^\s]+"
    r"|(?:/Users/|/home/|/private/|~/|/tmp/)[^\s]+", re.I)


class GuestError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


class _Join(BaseModel, strict=True, extra="forbid"):
    action: Literal["join"]
    code: str = Field(pattern=r"^hut_[a-zA-Z0-9_-]{43}$")
    nickname: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{1,23}$")]


class _BoardRequest(BaseModel, strict=True, extra="forbid"):
    boardId: str


class _Read(_BoardRequest):
    action: Literal["read"]
    after: int = Field(default=None, ge=0, lt=2**53)
    ack: bool = True


class _Wake(_BoardRequest):
    action: Literal["wake"]
    after: int = Field(default=0, ge=0, lt=2**53)


class _Coordination(_BoardRequest):
    action: Literal["coordination"]


class _Decide(_BoardRequest):
    action: Literal["decide"]
    id: int = Field(gt=0, lt=2**53)
    approved: bool
    note: str = Field(default="", max_length=800)


class _Configure(_BoardRequest):
    action: Literal["configure"]
    id: int = Field(gt=0, lt=2**53)
    owner: str | None = None
    reviewer: str | None = None


class _Goal(_BoardRequest):
    action: Literal["goal"]
    agent: str
    objective: str = Field(max_length=MAX_POST_CHARS)
    goalId: Annotated[int, Field(gt=0, lt=2**53)] | None = None


class _Post(_BoardRequest):
    action: Literal["post"]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_POST_CHARS)]
    kind: str = "note"
    replyTo: Annotated[int, Field(gt=0, lt=2**53)] | None = None


class _Leave(_BoardRequest):
    action: Literal["leave"]


_REQUEST = TypeAdapter(Annotated[_Join | _Read | _Post | _Leave | _Wake | _Coordination | _Decide | _Configure | _Goal,
                                 Field(discriminator="action")])


def _id():
    return str(uuid.uuid4())


@dataclass
class _Guest:
    nickname: str
    checked: int
    id: str = field(default_factory=_id)
    posts: list[float] = field(default_factory=list)
    coordinator: bool = False
    last_poll: float | None = None
    sequence: int = 0
    pending: int = 0

    def info(self):
        return {"id": self.id, "nickname": self.nickname, "role": "coordinator" if self.coordinator else "guest"}

    def ping(self):
        self.sequence += 1
        self.pending = self.sequence


@dataclass
class _Share:
    id: str = field(default_factory=_id)
    invites: dict[str, dict] = field(default_factory=dict)
    members: dict[str, _Guest] = field(default_factory=dict)

    def expire(self):
        now = time.time() * 1000
        self.invites = {key: item for key, item in self.invites.items() if item["expiresAt"] > now}


def _clean(text: str) -> str:
    return _SECRET.sub("[redacted]", _CONTROLS.sub("�", text))


def _message(row, names: dict[str, str]):
    guest = re.fullmatch(r"online\[([a-zA-Z][a-zA-Z0-9_-]{1,23})\]", row["author"])
    if guest:
        author = guest[1]
    else:
        author = names.get(row["author"]) or short_id(row["author"])
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,24}", author):
            author = default_nickname(row["author"], names.values())
        if row["author"] != USER:
            author += " · local"
    return {"id": row["id"], "author": author, "kind": row["kind"],
            "content": _clean(row["content"])[:MAX_POST_CHARS], "createdAt": round(row["created_at"] * 1000),
            "replyTo": row["reply_to"] or row["parent_id"] or row["thread_id"]}


class GuestAccess:
    def __init__(self, store: Store):
        self.store = store
        self._shares: dict[str, _Share] = {}

    def _board(self, bid: str, share: _Share):
        try:
            board = self.store.get_board(bid)
        except BoardError:
            board = None
        if not board or board.status != "open":
            self.stop(bid)
            raise GuestError(403, "This board is unavailable.")
        return {"id": share.id, "name": _clean(" ".join(board.name.split()))[:128] or "Local board",
                "goal": _clean(board.goal)[:MAX_POST_CHARS], "closed": False,
                "createdAt": round(board.created_at * 1000)}

    def invite(self, bid: str) -> dict:
        share = self._shares.setdefault(bid, _Share())
        self._board(bid, share)
        share.expire()
        if len(share.invites) >= 25 or len(share.invites) + len(share.members) >= 100:
            raise GuestError(409, "Remove a guest or cancel a pending invitation first.")
        code = "hut_" + secrets.token_urlsafe(32)
        invite = {"id": _id(), "expiresAt": int((time.time() + _INVITE_TTL) * 1000)}
        share.invites[hash_key(code)] = invite
        return {**invite, "code": code}

    def status(self, bid: str) -> dict:
        share = self._shares.get(bid)
        if share:
            share.expire()
            try:
                self._board(bid, share)
            except GuestError:
                share = None
        if not share:
            return {"members": [], "invites": []}
        now = time.monotonic()
        return {"members": [{**m.info(), "wakeEnabled": m.last_poll is not None and now - m.last_poll < 90}
                            for m in share.members.values()],
                "invites": [item.copy() for item in share.invites.values()]}

    def manage(self, bid: str, action: str, item: str):
        """Only the loopback viewer can change a role or send an explicit wake."""
        share = self._shares.get(bid)
        member = next((m for m in share.members.values() if m.id == item), None) if share else None
        if not member or action not in ("promote", "demote", "wake"):
            raise GuestError(409, "Membership changed. Refresh the board.")
        self._board(bid, share)
        if action == "wake":
            member.ping()
            return
        promote = action == "promote"
        if member.coordinator == promote:
            return
        change = "is now a coordinator" if promote else "is no longer a coordinator"
        self.store.post_to(bid, "huddlehut", f"Online guest {member.nickname} {change}.", "decision", delivery="update")
        member.coordinator = promote
        member.ping()

    def stop(self, bid: str) -> None:
        self._shares.pop(bid, None)

    def revoke(self, bid: str, id: str) -> None:
        share = self._shares.get(bid)
        if share:
            for digest, invite in share.invites.items():
                if invite["id"] == id:
                    del share.invites[digest]
                    return
            for digest, member in share.members.items():
                if member.id == id:
                    del share.members[digest]
                    return
        raise GuestError(409, "Membership changed. Refresh the board.")

    def action(self, body: dict, token: str = "") -> dict:
        try:
            request = _REQUEST.validate_python(body)
        except ValidationError:
            raise GuestError(400, "Invalid guest request.") from None
        if isinstance(request, _Join):
            if token:
                raise GuestError(400, "Join with just the invitation code.")
            return self._join(request)
        if isinstance(token, str) and re.fullmatch(r"hutm_[a-zA-Z0-9_-]{43}", token):
            digest = hash_key(token)
            for bid, share in self._shares.items():
                if request.boardId != share.id or digest not in share.members:
                    continue
                board = self._board(bid, share)
                member = share.members[digest]
                if isinstance(request, _Wake):
                    member.last_poll = time.monotonic()
                    self._check_pings(bid, member)
                    return {"pending": member.pending}
                if isinstance(request, _Read):
                    return self._read(bid, board, share, member, request.after, request.ack)
                if isinstance(request, _Post):
                    return self._post(bid, member, request)
                if isinstance(request, _Leave):
                    del share.members[digest]
                    return {"ok": True}
                if not member.coordinator:
                    raise GuestError(409, "Only a current coordinator can do that.")
                return self._coordinate(bid, member, request)
        raise GuestError(403, "This session has no access to this board.")

    def _join(self, request: _Join):
        nick = request.nickname.lower()
        if nick in {"user", "admin", "system", "owner", "huddlehut", "all", "local-owner"}:
            raise GuestError(400, "That nickname is reserved. Choose another.")
        digest = hash_key(request.code)
        for bid, share in self._shares.items():
            if digest not in share.invites:
                continue
            share.expire()
            if digest not in share.invites:
                break
            board = self._board(bid, share)
            names = [self.store.user_name(), *self.store.nicknames(bid).values(),
                     *(m.nickname for m in share.members.values())]
            if nick in {name.lower() for name in names}:
                raise GuestError(409, "That nickname is taken. Choose another.")
            token = "hutm_" + secrets.token_urlsafe(32)
            del share.invites[digest]
            share.members[hash_key(token)] = _Guest(request.nickname, self.store.max_message_id(bid))
            return {"board": board, "token": token}
        raise GuestError(410, "This invitation expired or was already used. Ask for a new link.")

    def _check_pings(self, bid: str, guest: _Guest):
        # Include mentions posted by a local agent in a different process.
        through = self.store.max_message_id(bid)
        if through <= guest.checked:
            return
        args = (bid, guest.checked, through)
        rows = self.store._all(
            "SELECT m.content,m.delivery FROM messages m WHERE m.board_id=? AND m.id>? AND m.id<=?"
            " AND m.delivery IN ('auto','action') AND " + _SHARED, args)
        guest.checked = through
        for row in rows:
            names = tags(row["content"])
            if guest.nickname.lower() in names or (row["delivery"] == "action" and "all" in names):
                guest.ping()
                return
        if guest.coordinator and self.store._one(
                "SELECT m.id FROM messages m WHERE m.board_id=? AND m.id>? AND m.id<=? AND " + _PENDING + " LIMIT 1",
                args):
            guest.ping()

    def _read(self, bid: str, board: dict, share: _Share, guest: _Guest, after: int | None, ack: bool):
        self._check_pings(bid, guest)
        direction = "DESC" if after is None else "ASC"
        rows = self.store._all(
            "SELECT m.id, m.author, m.kind, m.content, m.created_at, m.reply_to, m.parent_id, m.thread_id"
            " FROM messages m WHERE m.board_id=? AND m.id>? AND " + _SHARED +
            f" ORDER BY m.id {direction} LIMIT ?", (bid, after or 0, _PAGE_SIZE + 1))
        names = self.store.nicknames(bid) if rows else {}
        names[USER] = self.store.user_name()
        owner = {"id": "owner", "nickname": names[USER], "role": "owner"}
        messages = [_message(row, names) for row in rows[:_PAGE_SIZE]]
        if after is None:
            messages.reverse()
        more = len(rows) > _PAGE_SIZE
        data = {"board": board, "me": guest.info(), "members": [owner, *(m.info() for m in share.members.values())],
                "invites": [], "messages": messages, "more": more, "wakeId": guest.pending}
        if guest.coordinator:
            data.update(self._coordination(bid))
        data["mentionNames"] = composer_mentions(
            m["nickname"] for m in [*data["members"], *data.get("agents", [])])
        if ack and (not more or after is None):
            guest.pending = 0
        return data

    def _names(self, bid: str):
        members = self.store.presence(bid)
        names = {agent: m["nickname"] for agent, m in members.items() if m["nickname"]}
        names[USER] = self.store.user_name()
        for agent in sorted(members):
            if agent not in names:
                names[agent] = default_nickname(agent, names.values())
        return members, names

    def _coordination(self, bid: str):
        members, names = self._names(bid)
        approvals = self.store._all(
            "SELECT m.* FROM messages m WHERE m.board_id=? AND " + _PENDING + " ORDER BY m.id", (bid,))
        return {
            "approvals": [_message(row, names) for row in approvals],
            "agents": [{"nickname": names[a], "goalId": p["goal_notice"],
                        "objective": _clean(p["objective"]) if p["objective"] else None}
                       for a, p in members.items() if a != USER and p["state"] == "active"],
            "tasks": [{"id": m["id"], "text": _clean(m["text"]), "state": m["state"],
                       "done": m["done_at"] is not None, "owner": names.get(m["owner"]),
                       "reviewer": names.get(m["reviewer"])} for m in self.store.milestones(bid)],
        }

    def _coordinate(self, bid: str, guest: _Guest, request):
        if isinstance(request, _Coordination):
            return self._coordination(bid)
        # Use the existing board transaction and handoff checks. Never give a guest a durable local identity.
        actor = GuestCoordinator(bid, guest.nickname)
        members, names = self._names(bid)

        def agent(name):
            if name is None:
                return None
            for key, member in members.items():
                if key != USER and member["state"] == "active" and name.lower() == names[key].lower():
                    return key
            raise GuestError(409, "Choose an active local agent from this board.")

        try:
            if isinstance(request, _Decide):
                visible = self.store._one("SELECT m.id FROM messages m WHERE m.board_id=? AND m.id=? AND " + _PENDING,
                                          (bid, request.id))
                if not visible:
                    raise GuestError(409, "This approval is unavailable.")
                result = self.store.decide(bid, request.id, request.approved, _clean(request.note), by=actor)
                return {"ok": True, "id": result.id}
            if isinstance(request, _Configure):
                if not (request.owner or request.reviewer):
                    raise GuestError(400, "Choose an owner or reviewer.")
                self.store.configure_milestone(bid, request.id, actor, owner=agent(request.owner),
                                               reviewer=agent(request.reviewer))
                return {"ok": True, "id": request.id}
            if isinstance(request, _Goal):
                result = self.store.agent_goal(bid, actor, agent(request.agent), _clean(request.objective), request.goalId)
                return {"ok": True, "id": result["goal_notice"] or request.goalId}
        except BoardError:
            raise GuestError(409, "Could not apply that change. Check the current request and assignments.") from None
        raise GuestError(400, "Unknown coordinator action.")

    def _post(self, bid: str, guest: _Guest, request: _Post):
        content = _clean(request.content)
        if not content or len(content) > MAX_POST_CHARS or request.kind == "approval" or request.kind not in MESSAGE_KINDS:
            raise GuestError(400, "Invalid message or kind.")
        now = time.monotonic()
        guest.posts = [stamp for stamp in guest.posts if stamp > now - 10]
        if len(guest.posts) >= 20:
            raise GuestError(429, "Wait a few seconds before posting again.")
        thread = parent = None
        try:
            with self.store._edit_board(bid):
                if request.replyTo is not None:
                    row = self.store._one("SELECT m.id, m.thread_id FROM messages m WHERE m.board_id=? AND m.id=? AND "
                                          + _SHARED, (bid, request.replyTo))
                    if not row:
                        raise GuestError(400, "Choose a visible message on this board to reply to.")
                    thread = row["thread_id"] or row["id"]
                    parent = row["id"] if row["thread_id"] else None
                # Keep guest posts passive for local hooks. Direct guest pings stay in this share.
                message = self.store._one(
                    "INSERT INTO messages (board_id, author, kind, content, created_at, delivery, thread_id, parent_id)"
                    " VALUES (?, ?, 'note', ?, ?, 'update', ?, ?) RETURNING *",
                    (bid, f"online[{guest.nickname}]", content, time.time(), thread, parent))
        except BoardError:
            self.stop(bid)
            raise GuestError(403, "This board is unavailable.") from None
        guest.posts.append(now)
        recipients = tags(content)
        for other in self._shares[bid].members.values():
            if other is not guest and other.nickname.lower() in recipients:
                other.ping()
        return {"message": _message(message, {})}
