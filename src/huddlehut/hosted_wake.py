"""Opt-in guest wake links. Only the guest's hooks can name a local session."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import NamedTuple

from . import hook, hosted
from .store import BoardError


class Ping(NamedTuple):
    id: int


def _session(client: str | None, thread: str | None) -> str:
    if not client:
        return ""
    sid = client.partition(":")[2]
    if (thread and thread != sid) or not re.fullmatch(r"[\w.-]+", sid):
        return ""
    return sid


def _membership(guest: hosted.HostedBoard) -> str:
    # Bind consent to this membership even if a session later joins another board.
    binding = json.dumps([guest.origin, guest.board_id, guest.token])
    return hashlib.sha256(binding.encode()).hexdigest()


def enable(client: str | None, thread: str | None, guest: hosted.HostedBoard) -> None:
    sid = _session(client, thread)
    if not sid or guest.path != hosted._session_path(client):
        raise BoardError("Guest wakes need a stable Codex or Claude Code session with Huddle Hut hooks.")
    current = hook.load(sid)
    if current and current.get("hosted") != client:
        raise BoardError("Another board is already linked to these hooks.")
    membership = _membership(guest)
    if current.get("membership") != membership:
        # Require a subsequent local Stop hook before any idle wake is possible.
        hook.save(sid, {"hosted": client, "membership": membership,
                        "client": "codex" if thread else "claude", "active": time.time()})


def disable(client: str | None, thread: str | None) -> None:
    sid = _session(client, thread)
    if sid and hook.load(sid).get("hosted") == client:
        hook.unlink(sid)


def pending(sid: str, state: dict) -> list[Ping]:
    """Peek without advancing the guest inbox. Only a sequence number crosses into hooks."""
    if sid != _session(state["hosted"], None) or time.time() < max(
            state.get("retry_after", 0), state.get("last_guest_wake", 0) + 30):
        return []
    try:
        guest = hosted.HostedBoard.load(state["hosted"])
        if guest is None or _membership(guest) != state["membership"]:
            raise hosted.AccessEnded("membership changed")
        data = hosted._request(guest.origin, "wake", guest.token, boardId=guest.board_id, after=guest.cursor)
    except hosted.AccessEnded:
        if hook.load(sid) == state:
            hook.unlink(sid)
        return []
    except BoardError:
        if hook.load(sid) == state:
            hook.save(sid, {**state, "retry_after": time.time() + 60})
        return []
    number = data.get("pending")
    seen = max(state.get("woken", 0), state.get("notified", 0))
    if type(number) is int and seen < number < 2**53 and hook.load(sid) == state:
        return [Ping(number)]
    return []
