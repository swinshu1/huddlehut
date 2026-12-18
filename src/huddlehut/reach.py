"""Whether a board message can reach an agent, and whether the agent is answering.

From the database alone, so every host sharing a board sees the same thing:

  working          acted on the board in the last WORKING_WITHIN seconds
  idle             not acting, but its hooks are linked, so a mention wakes it
  unlinked         its hooks never ran here (no working folder recorded): mentions reach it only when it
                   next uses a board tool, and nothing can wake it
  not responding   something that needs it has waited over STUCK_AFTER seconds and it hasn't acted since:
                   its session may be stuck, errored or gone

The viewer shows the last two on the agent, and an agent that @-names one is told not to wait on it.
"""

from __future__ import annotations

import time

from .mentions import mention_names, needs, tags, wake_recipients
from .store import SERVER_LEVEL, USER

WORKING_WITHIN = 120
STUCK_AFTER = 600


def reach_of(store, board_id: str, agent: str, p: dict, now: float | None = None, *,
             presence=None, requests=None) -> dict:
    """{"status", "linked", "waiting" (how many messages need it), "since" (the oldest one's time),
    "current" (its board server runs the current feature level; else restarting its session updates it)}."""
    now = now or time.time()
    # what needs it and arrived after it last acted; a ping the wake service delivered still waits on an answer
    fresh = store.unread(board_id, agent, limit=None, include_wake_deliveries=True,
                         wake_only=True, after_time=p["seen_at"])
    waiting = needs(store, board_id, agent, fresh, presence=presence, requests=requests)
    since = waiting[0].created_at if waiting else None
    linked = bool(p.get("cwd"))
    if since and now - since > STUCK_AFTER and p["seen_at"] < since:
        status = "not responding"
    elif now - p["seen_at"] <= WORKING_WITHIN:
        status = "working"
    elif not linked:
        status = "unlinked"
    else:
        status = "idle"
    return {"status": status, "linked": linked, "waiting": len(waiting), "since": since,
            "current": (p.get("level") or 0) >= SERVER_LEVEL}


def reach(store, board_id: str, *, presence=None) -> dict[str, dict]:
    """reach_of for every agent still on the board."""
    if presence is None:
        presence = store.presence(board_id)
    now, requests = time.time(), {}
    return {a: reach_of(store, board_id, a, p, now, presence=presence, requests=requests) for a, p in presence.items()
            if a != USER and p["state"] != "left"}


def _age(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m}m" if m < 120 else f"{m // 60}h"


def unreachable_note(store, board_id: str, content: str, author: str, *, message=None) -> str:
    """Warn when a directed request cannot reach its recipient."""
    targeted_agent = message.target if message is not None and message.delivery == "action" else None
    recipients = wake_recipients(message) if message is not None else tags(content)
    if not recipients and targeted_agent is None:
        return ""
    presence = store.presence(board_id)
    notes, requests = [], {}
    for agent, p in presence.items():
        if agent in (author, USER) or p["state"] == "left":
            continue
        names = mention_names(agent, presence)
        if p.get("nickname"):
            names.add(p["nickname"])
        if agent != targeted_agent and not recipients & {n.lower() for n in names}:
            continue
        r = reach_of(store, board_id, agent, p, presence=presence, requests=requests)
        name = p.get("nickname") or agent
        if r["status"] == "not responding":
            notes.append(f"{name} hasn't acted on the board for {_age(time.time() - p['seen_at'])} and "
                         f"{r['waiting']} message(s) wait for it; its session may be stuck. Don't wait on it.")
        elif r["status"] == "unlinked":
            notes.append(f"{name}'s hooks aren't linked, so nothing wakes it: it sees this only when it next "
                         f"uses a board tool.")
    return "".join("\n" + n for n in notes)
