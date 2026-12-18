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


def preview_ids(store, reader: str, msgs) -> set[int]:
    """Only condense background traffic. A preview never determines whether to wake an agent."""
    from .store import USER

    candidates = [m for m in msgs if m.kind in ("status", "note", "result", "answer")
                  and m.author not in (USER, reader, "huddlehut") and not m.target
                  and m.delivery != "action" and len(m.content) > 140]
    if not candidates:
        return set()
    board = candidates[0].board_id
    members = store.presence(board)
    if members.get(reader, {}).get("coordinator_notice") is not None or sum(p["state"] == "active" for p in members.values()) < 3:
        return set()
    names = mention_names(reader, members) | set(EVERYONE_WORDS)
    if nick := members.get(reader, {}).get("nickname"):
        names.add(nick)
    parents = {m.id: m for m in store.messages_by_id(board, (m.reply_to for m in candidates if m.reply_to))}
    tasks = store.milestones(board)
    mine = {t["id"] for t in tasks if reader in (t["owner"], t["reviewer"])}
    relevant = mine | {d for t in tasks if t["id"] in mine for d in t["depends_on"]}
    relevant.update(t["id"] for t in tasks if mine.intersection(t["depends_on"]))
    previews = set()
    for m in candidates:
        parent = parents.get(m.reply_to)
        if parent and parent.author in (reader, USER):
            continue
        text = m.content + ("\n" + parent.content if parent else "")
        if _recipients(text) & names or relevant.intersection(map(int, re.findall(r"\bm(\d{1,18})\b", text, re.I))):
            continue
        previews.add(m.id)
    return previews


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


def wake_requests(store, state, *, waiting=False, after_id: int | None = None) -> list:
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
    return needs(store, board, me, msgs)


def needs(store, board_id: str, me: str, msgs, *, presence=None, requests=None) -> list:
    """Only deliberate requests for this agent can interrupt it or start an idle turn."""
    names = None
    coordinator = None
    ids = {m.id for m in msgs if m.kind in ("approval", "question", "blocker")}
    ids.update(m.reply_to for m in msgs if m.kind == "answer" and m.reply_to and m.delivery == "auto")
    # A single reach report often checks the same requests for many readers.
    if requests is None:
        requests = {}
    if missing := ids - requests.keys():
        requests.update(store.request_statuses(board_id, missing))
    urgent = []
    for message in msgs:
        if message.author == me or message.delivery in ("fyi", "update"):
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
        recipients = wake_recipients(message)
        if not recipients:
            continue
        if names is None:
            if presence is None:
                presence = store.presence(board_id)
            names = _aliases(presence, me, msgs) | set(EVERYONE_WORDS)
        if recipients & names:
            urgent.append(message)
    return urgent
