"""Addressing and wake routing shared by the board, viewer, and hooks."""

from __future__ import annotations

import re
from functools import lru_cache

EVERYONE_WORDS = ("all", "everyone", "everybody", "agents", "team")
USER_WORDS = ("user", "human")
TAG = re.compile(r"(?<![\w-])@([\w-]+)")
LEADING_TAGS = re.compile(r"(?m)^[ \t]*(?:[-+*>][ \t]+)?((?:@[\w-]+[ \t,;:]*)+)")
LEADING_NAME = re.compile(r"(?m)^[ \t]*(?:[-+*>][ \t]+)?([\w-]+)[,:](?=\s|$)")
INDENTED_CODE = re.compile(r"(?m)^(?: {4}|\t)")
REQUEST_KINDS = {"question", "blocker", "note"}
ACKNOWLEDGMENT = re.compile(
    r"(?:ok(?:ay)?|ack(?:nowledged)?|(?:thanks|thank you)(?: for the update)?|noted|got it|on it|will (?:check|do)|👍|👌|✅)",
    re.I)


@lru_cache(maxsize=2048)
def _without_code(text: str) -> str:
    if "`" not in text and "~~~" not in text and not INDENTED_CODE.search(text):
        return text
    from .post_markdown import post_prose

    return post_prose(text, keep_lines=True)


def mention_names(me: str, others) -> set[str]:
    """How other agents may address this one: full name, 4-char tag, and the plain tool name
    ("codex", "claude-code", "claude") when no other agent on the board shares it."""
    names = {me}
    base, _, tag = me.rpartition("-")
    if base and re.fullmatch(r"[0-9a-f]{4}", tag):
        names.add(tag)
        other_bases = {o.rpartition("-")[0] for o in others if o != me}
        if base not in other_bases:
            names.add(base)
            short = base.split("-")[0]
            if short != base and short not in {b.split("-")[0] for b in other_bases}:
                names.add(short)
    return names


def composer_mentions(names) -> list[str]:
    """Add the board-wide aliases to the names visible to this viewer."""
    return sorted({name.lower() for name in names}.union(EVERYONE_WORDS, USER_WORDS))


def tags(text: str) -> set[str]:
    """The @tags outside code in a message, lowercased."""
    return _tags(_without_code(text))


def _tags(text: str) -> set[str]:
    return {t.lower() for t in TAG.findall(text)}


def _recipients(content: str, *, directed: bool = False) -> set[str]:
    prose = _without_code(content)
    if directed:
        names = {name for prefix in LEADING_TAGS.findall(prose) for name in _tags(prefix)}
    else:
        names = _tags(prose)
    return names | {name.lower() for name in LEADING_NAME.findall(prose) if name.lower() not in EVERYONE_WORDS}


def _acknowledgment(message) -> bool:
    # Code is evidence in a reply even though its @tags are never addressees.
    text = TAG.sub("", LEADING_NAME.sub("", message.content)).strip(" \t\r\n,:.!*")
    return bool(ACKNOWLEDGMENT.fullmatch(text)) or (message.kind == "answer" and not text)


def agent_names(store, board_id: str) -> set[str]:
    """Every way to @ an agent on this board, lowercased: nicknames, ids, tags, unique tool names."""
    from .store import USER

    labels = store.labels(board_id)
    agents = (set(store.presence(board_id)) | set(labels)) - {USER}
    names = {n.lower() for a, n in labels.items() if a != USER}
    for a in agents:
        names |= {n.lower() for n in mention_names(a, agents)}
    return names


def addressable(store, board_id: str) -> set[str]:
    """Every @tag someone on this board answers to: agents, everyone, and the user (by any name)."""
    return agent_names(store, board_id) | set(EVERYONE_WORDS) | set(USER_WORDS) | {store.user_name().lower()}


def names_agents(store, board_id: str, text: str) -> bool:
    """Whether a message @-addresses an agent on this board, or everyone."""
    return bool(tags(text) & (agent_names(store, board_id) | set(EVERYONE_WORDS)))


def has_action_recipient(store, board_id: str, content: str) -> bool:
    """A deliberate action names an agent, the user, or everyone."""
    recipients = _recipients(content)
    return bool(recipients and (recipients.intersection(EVERYONE_WORDS) or recipients & addressable(store, board_id)))


def _aliases(presence, me: str, msgs) -> set[str]:
    names = mention_names(me, set(presence) | {m.author for m in msgs})
    nick = (presence.get(me) or {}).get("nickname")
    if nick:
        names.add(nick)
    return {name.lower() for name in names}


def wake_recipients(message) -> set[str]:
    """Free-text recipients of a post eligible to wake an agent."""
    from .store import USER

    if message.delivery in ("fyi", "update") or message.target is not None:
        return set()
    if message.delivery == "action" or message.author == USER:
        return _recipients(message.content)
    if message.kind not in REQUEST_KINDS or (message.kind == "note" and _acknowledgment(message)):
        return set()
    return _recipients(message.content, directed=message.kind == "note")


def wake_requests(store, state, *, waiting=False, after_id: int | None = None, routing=None) -> list:
    """Codex and Claude must watch for the user's answer even when other work is on hold."""
    from .store import USER

    board, me = state["board"], state["me"]
    if after_id is None:
        after_id = state.get("notified", 0)
    msgs = store.unread(board, me, limit=None, wake_only=True, after_id=after_id)
    if waiting:
        # A viewer broadcast can be implicit. Only a direct message, deliberate action or
        # answer can interrupt a session waiting for user input. Leave all other posts unread.
        msgs = [m for m in msgs if (m.kind == "decision" and m.target == me) or
                (m.author == USER and (m.kind == "answer" or m.delivery == "action" or
                                      not tags(m.content).intersection(EVERYONE_WORDS)))]
    return needs(store, board, me, msgs, routing=routing)


def needs(store, board_id: str, me: str, msgs, *, presence=None, routing=None, inbox=False) -> list:
    """Route direct requests. A live inbox can also include tagged updates that never wake a worker."""
    names = None
    coordinator = None
    broadcast_start = None
    ids = {m.id for m in msgs if m.kind in ("approval", "question", "blocker")}
    ids.update(m.reply_to for m in msgs if m.kind == "answer" and m.reply_to and m.delivery == "auto")
    # Reuse a board snapshot across readers and pages for this pass only.
    if routing is None:
        routing = {}
    requests = routing.setdefault("requests", {})
    if presence is None:
        presence = routing.get("presence")
    if missing := ids - requests.keys():
        requests.update(store.request_statuses(board_id, missing))
    urgent = []
    for message in msgs:
        if message.author == me or message.delivery == "fyi" or (message.delivery == "update" and not inbox):
            continue
        if message.id in requests and not requests[message.id]["pending"]:
            continue
        if message.target is not None:
            if message.delivery == "action" and message.target == me:
                urgent.append(message)
            continue
        if message.kind == "approval":
            if coordinator is None:
                if presence is None:
                    coordinator = me in store.coordinators(board_id)
                else:
                    member = presence.get(me, {})
                    coordinator = member.get("state") == "active" and member.get("coordinator_notice") is not None
            if coordinator:
                urgent.append(message)
            continue
        if message.delivery == "auto" and message.kind == "answer" and message.reply_to:
            asked = requests.get(message.reply_to)
            if (asked and asked["kind"] != "approval" and asked["author"] == me
                    and not _acknowledgment(message)):
                urgent.append(message)
                continue
        recipients = _recipients(message.content) if inbox else wake_recipients(message)
        if not recipients:
            continue
        if names is None:
            if presence is None:
                presence = routing["presence"] = store.presence(board_id)
            names = _aliases(presence, me, msgs)
        if recipients & names:
            urgent.append(message)
        elif recipients.intersection(EVERYONE_WORDS):
            # A tool call alone sets working. Use assignments so opening an inbox can't
            # turn old broadcasts into new work for an otherwise free agent.
            member = presence.get(me, {})
            if broadcast_start is None:
                if "starts" not in routing:
                    routing["starts"] = store._tasks(board_id).assignment_starts
                starts = (member.get("goal_notice"), routing["starts"].get(me))
                broadcast_start = min((i for i in starts if i is not None), default=float("inf"))
            if message.id > broadcast_start or (member.get("waiting") and message.created_at >= member["waiting_at"]):
                urgent.append(message)
    return urgent
