"""Who a message is addressed to. One definition, shared by the hooks (who to wake or keep going), the
board server (flagging "@you", warning about names nobody answers to) and the viewer (the user's message
goes to everyone unless it names someone). Standard library only: hooks import it on every tool call."""

from __future__ import annotations

import re

EVERYONE_WORDS = ("all", "everyone", "everybody", "agents", "team")
USER_WORDS = ("user", "human")
EVERYONE = re.compile(rf"(?<![\w-])@(?:{'|'.join(EVERYONE_WORDS)})\b", re.I)
TAG = re.compile(r"(?<![\w-])@([\w-]+)")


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


def mentions(text: str, names: set[str]) -> bool:
    """Whether text addresses an agent known by these names (or everyone)."""
    return bool(EVERYONE.search(text)) or names_in(text, names)


def name_pattern(names) -> re.Pattern | None:
    """One regex that finds any of these names (with or without the @); build once, test many posts."""
    if not names:
        return None
    alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w-])@?(?:{alts})(?![\w-])", re.I)


def names_in(text: str, names) -> bool:
    """Whether text names any of these (with or without the @), everyone-words aside."""
    pattern = name_pattern(names)
    return bool(pattern and pattern.search(text))


def tags(text: str) -> set[str]:
    """The @tags in a message, lowercased."""
    return {t.lower() for t in TAG.findall(text)}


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


def _aliases(store, board_id: str, me: str, msgs) -> set[str]:
    names = mention_names(me, set(store.presence(board_id)) | {m.author for m in msgs})
    nick = store.nicknames(board_id).get(me)
    if nick:
        names.add(nick)
    return {name.lower() for name in names}


def pings(store, board_id: str, me: str, msgs) -> list:
    """Only explicit @tags for this agent or everyone can start an idle Codex turn."""
    if not msgs:
        return []
    names = _aliases(store, board_id, me, msgs) | set(EVERYONE_WORDS)
    return [m for m in msgs if tags(m.content) & names]


def needs(store, board_id: str, me: str, msgs) -> list:
    """Unread messages that call for this agent: ones that mention it (or everyone), replies to its posts,
    and questions or blockers that name no agent (anyone may answer). A question for someone else isn't
    this agent's to answer, so it doesn't wake it or keep it from stopping."""
    if not msgs:
        return []
    mine = {r["id"] for r in store._all("SELECT id FROM messages WHERE board_id=? AND author=?", (board_id, me))}
    names = _aliases(store, board_id, me, msgs)
    others = name_pattern(agent_names(store, board_id) - names)  # built once for every post below
    approver = me in store.approvers(board_id)

    def for_me(m) -> bool:
        if m.reply_to in mine or mentions(m.content, names):
            return True
        if m.kind == "approval":  # for the user and the approvers they named
            return approver and m.author != me
        return m.kind in ("question", "blocker") and not (others and others.search(m.content))

    return [m for m in msgs if for_me(m)]
