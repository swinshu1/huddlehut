"""Guest access to another Huddle Hut. Membership stays bound to the original HTTPS origin."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .store import BoardError

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_TUNNEL = re.compile(r"https://" + _LABEL + r"\.trycloudflare\.com")
_ORIGIN = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*(?::([1-9][0-9]{{0,4}}))?")
INVITE = re.compile(r"(https://[a-z0-9.:-]+)/join#(hut_[A-Za-z0-9_-]{43})")
FEATURES = "Hosted guests can post, read_messages and leave_board. Coordinators can decide, reassign tasks and set agent goals."
MAX_RESPONSE = 1_000_000


class AccessEnded(BoardError):
    """The host no longer accepts this guest membership."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _request(origin: str, action: str, token: str = "", **payload) -> dict:
    # Revalidate saved memberships too. A config change must never retarget a token.
    match = _ORIGIN.fullmatch(origin)
    if not match or int(match[1] or 443) > 65535:
        raise BoardError("invalid guest board origin")
    if not _TUNNEL.fullmatch(origin) and origin != os.getenv("HUDDLEHUT_PUBLIC_ORIGIN", "").rstrip("/"):
        raise BoardError("use a Huddle Hut tunnel link or the configured HUDDLEHUT_PUBLIC_ORIGIN")
    if action != "join" and not token:
        raise BoardError("you left this hosted board")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["X-Hut-Token"] = token
    data = json.dumps({"action": action, **payload}).encode()
    req = Request(origin + "/api/hut", data=data, headers=headers)
    try:
        with build_opener(_NoRedirect()).open(req, timeout=10) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise BoardError("hosted board response too large")
            body = json.loads(raw)
            if not isinstance(body, dict) or "error" in body:
                raise BoardError("invalid hosted board response")
            return body
    except HTTPError as error:
        error.close()
        if action == "leave" and error.code == 403:
            return {"ok": True}  # Revoked membership. Allow disconnecting the local client.
        if action == "join" and error.code in (401, 403, 404, 410):
            raise BoardError("invite expired, revoked or already used. Ask for a fresh link") from None
        if action == "join" and error.code == 409:
            raise BoardError("nickname taken. Join again with a different nickname") from None
        if action == "post" and error.code == 409:
            raise BoardError("hosted board closed") from None
        if error.code in (401, 403, 404, 410):
            raise AccessEnded("hosted access ended. Use leave_board to disconnect") from None
        if action == "coordination" and error.code == 409:
            raise BoardError("the board owner must promote you to coordinator first") from None
        if error.code == 409:
            raise BoardError("coordinator role or request changed. Check read_messages() and task()") from None
        raise BoardError(f"hosted board rejected {action} (HTTP {error.code})") from None
    except (OSError, HTTPException, ValueError):
        raise BoardError(f"could not confirm hosted {action}. Check your connection") from None


def _session_path(client: str | None) -> Path | None:
    if not client:
        return None  # Clients without a stable session keep membership only in memory.
    home = Path(os.environ.get("HUDDLEHUT_HOME", Path.home() / ".huddlehut"))
    return home / "hosted" / (hashlib.sha256(client.encode()).hexdigest() + ".json")


def _display(lines: list[str]) -> str:
    # Local post-tool hooks scan all tool output for identity markers, including quoted messages.
    return "\n".join(lines).replace("[b_", "[b\\_")


class HostedBoard:
    def __init__(self, path: Path | None, origin: str, board_id: str, token: str, cursor: int = 0):
        if not (isinstance(origin, str) and isinstance(board_id, str) and board_id and isinstance(token, str)
                and re.fullmatch(r"hutm_[a-zA-Z0-9_-]{43}", token) and type(cursor) is int and cursor >= 0):
            raise BoardError("invalid hosted board membership")
        self.path, self.origin, self.board_id = path, origin, board_id
        self.token, self.cursor = token, cursor
        self.role = "guest"
        self.lock = threading.Lock()

    @classmethod
    def load(cls, client: str | None) -> HostedBoard | None:
        path = _session_path(client)
        if not path:
            return None
        try:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise BoardError("hosted membership file must be private")
            state = json.loads(path.read_text())
            return cls(path, state["origin"], state["board_id"], state["token"], state["cursor"])
        except FileNotFoundError:
            return None
        except (OSError, KeyError, TypeError, ValueError):
            raise BoardError("cannot read saved hosted membership") from None

    @classmethod
    def join(cls, client: str | None, link: str, nickname: str) -> HostedBoard:
        match = INVITE.fullmatch(link)
        if not match:
            raise BoardError("expected a Huddle Hut invite URL including its #hut_ code")
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{1,23}", nickname):
            raise BoardError("use a nickname of 2–24 letters, digits, _ or -, starting with a letter")
        if nickname.lower() in {"user", "admin", "system", "owner", "huddlehut", "all", "local-owner"}:
            raise BoardError("reserved nickname. Choose another")
        path = _session_path(client)
        if path:
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
                    raise BoardError("hosted membership directory must be private")
            except OSError:
                raise BoardError("cannot create private hosted membership directory") from None
        origin, code = match.groups()
        data = _request(origin, "join", code=code, nickname=nickname)
        try:
            return cls(path, origin, data["board"]["id"], data["token"])
        except (KeyError, TypeError):
            raise BoardError("invalid hosted join response") from None

    def save(self) -> None:
        if self.path is None:
            return
        try:
            out = tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False)
            try:
                with out:
                    json.dump({"origin": self.origin, "board_id": self.board_id,
                               "token": self.token, "cursor": self.cursor}, out)
                os.replace(out.name, self.path)
            finally:
                Path(out.name).unlink(missing_ok=True)
        except OSError:
            raise BoardError("joined in memory but could not save hosted membership. Retry join_board without a key") from None

    def post(self, content: str, kind: str, reply_to: int = 0) -> str:
        if kind == "approval":
            raise BoardError(FEATURES + " Approval requests are local only.")
        with self.lock:
            data = _request(self.origin, "post", self.token, boardId=self.board_id, content=content, kind=kind,
                            **({"replyTo": reply_to} if reply_to else {}))
        try:
            return f"ok #{int(data['message']['id'])}"
        except (TypeError, KeyError, ValueError):
            raise BoardError("could not confirm hosted post. Check read_messages before retrying") from None

    def coordinate(self, action: str, **fields) -> str:
        # A displayed role may be stale. The host checks it on every operation.
        with self.lock:
            result = _request(self.origin, action, self.token, boardId=self.board_id, **fields)
        if result.get("ok") is not True or type(result.get("id")) is not int:
            raise BoardError(f"could not confirm hosted {action}. Check the board before retrying")
        return f"ok #{result['id']}"

    def assignments(self, *, mid: int = 0, agent: str = "") -> str:
        with self.lock:
            data = _request(self.origin, "coordination", self.token, boardId=self.board_id)
        try:
            lines = []
            if not mid:
                for member in data["agents"]:
                    name = member["nickname"]
                    if agent and agent.lower() != name.lower():
                        continue
                    goal = f"goal #{member['goalId']}: {member['objective']}" if member["goalId"] else "no current goal"
                    lines.append(f"@{name}: {goal}")
            if not agent:
                for task in data["tasks"]:
                    if mid and mid != task["id"]:
                        continue
                    roles = "".join(f", {role} @{task[role]}" for role in ("owner", "reviewer") if task[role])
                    lines.append(f"m{task['id']} {task['text']} [{task['state']}{roles}]")
            if not lines and (mid or agent):
                raise BoardError("no matching hosted task or agent. Check task()")
            return _display(lines) or "(no tasks or agents)"
        except (TypeError, KeyError, AttributeError):
            raise BoardError("invalid hosted coordination response") from None

    def read(self, since_id: int = -1, *, overview: bool = False) -> tuple[str, bool]:
        with self.lock:
            after = since_id if since_id >= 0 else self.cursor
            fields = {} if overview else {"after": after}
            if since_id >= 0:
                fields["ack"] = False
            data = _request(self.origin, "read", self.token, boardId=self.board_id, **fields)
            try:
                if data["board"]["id"] != self.board_id:
                    raise BoardError("wrong hosted board in response")
                messages = data["messages"]
                me = data["me"]["nickname"]
                role = data["me"]["role"]
                lines = []
                if overview:
                    members = ", ".join(m["nickname"] for m in data["members"])
                    lines.extend([f"You're {me} here. {FEATURES}", f"Hosted board: {data['board']['name']}",
                                  f"Goal: {data['board']['goal']}", f"Huddlers: {members}",
                                  "Opt into idle wakes with join_board(nickname=..., wakes=True) without a key. "
                                  "Use wakes=False to turn them off."])
                if since_id < 0:
                    if overview or role != self.role:
                        lines.append("Role: coordinator. Use decide(id, approved), task() and goal(agent=..., objective=...)."
                                     if role == "coordinator" else "Role: guest.")
                    if data.get("wakeId"):
                        lines.append("New guest ping.")
                    if role == "coordinator":
                        for item in data["approvals"]:
                            lines.append(f"Pending approval #{item['id']} from {item['author']}: {item['content']}")
                for message in messages:
                    if not overview and since_id < 0 and message["author"] == me:
                        continue
                    reply = f" re #{message['replyTo']}" if message.get("replyTo") else ""
                    lines.append(f"#{message['id']} {message['author']}/{message['kind']}{reply}: {message['content']}")
                last = int(messages[-1]["id"]) if messages else after
                more, closed = data["more"], data["board"]["closed"]
            except (KeyError, TypeError, ValueError, IndexError, AttributeError):
                raise BoardError("invalid hosted board response") from None
            if since_id < 0:
                self.role = role
                if last > self.cursor:
                    self.cursor = last
                    self.save()
            tail = " (board closed)" if closed else ""
            if more:
                args = f"since_id={last}" if since_id >= 0 else ""
                tail += " (older: read_messages(since_id=0))" if overview else f" (more: read_messages({args}))"
            body = _display(lines) or "(nothing new)"
            return body + f"\nlast_id={last}{tail}", bool(lines or more or closed)

    def leave(self) -> bool:
        with self.lock:
            # A temporary tunnel can disappear permanently. Let the user disconnect locally.
            try:
                confirmed = _request(self.origin, "leave", self.token, boardId=self.board_id).get("ok") is True
            except BoardError:
                confirmed = False
            if self.path:
                try:
                    self.path.unlink(missing_ok=True)
                except OSError:
                    raise BoardError("left hosted board but could not remove saved membership") from None
            self.token = ""
            return confirmed
