"""Viewer-approved connections for clients that provide a stable conversation ID."""

import re
import secrets
import time

from .store import BoardError, Pairing, Store, tool_of

TTL = 120


def current(store: Store, client: str | None, agent: str) -> Pairing | None:
    if not client:
        return None
    row = store._one("SELECT board_id, nickname FROM pairings WHERE client=? AND agent=? AND board_id IS NOT NULL",
                     (client, agent))
    return Pairing(client, agent, row["board_id"], row["nickname"]) if row else None


def request(store: Store, client: str | None, agent: str, nickname: str) -> Pairing | str:
    """Retries retain the label until expiry. Only a confirmed request returns a binding."""
    if not client or store.owner_of(agent) != client:
        raise BoardError("pairing needs a stable session ID. Join with a board key instead")
    nick = nickname.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,15}", nick):
        raise BoardError("choose a short one-word nickname for pairing")
    with store.db.tx():
        now = time.time()
        store.db.execute("DELETE FROM pairings WHERE (board_id IS NULL AND expires_at<=?)"
                         " OR (client=? AND agent<>?)", (now, client, agent))
        store.db.execute("INSERT INTO pairings (client, agent, nickname, code, expires_at)"
                         " VALUES (?, ?, ?, ?, ?) ON CONFLICT (client) DO NOTHING",
                         (client, agent, nick, secrets.token_hex(4).upper(), now + TTL))
        row = store._one("SELECT * FROM pairings WHERE client=? AND agent=?", (client, agent))
        if row["board_id"]:
            return Pairing(client, agent, row["board_id"], row["nickname"])
        return (f"Pairing {row['code']} for {row['nickname']}. Ask the user to select this label under Add agent "
                "on the intended board within two minutes. Retry join_board with the same nickname after confirmation.")


def pending(store: Store) -> list[dict]:
    rows = store._all("SELECT code, nickname, agent FROM pairings WHERE board_id IS NULL AND expires_at>?"
                      " ORDER BY expires_at", (time.time(),))
    return [{"code": r["code"], "nickname": r["nickname"], "tool": tool_of(r["agent"])} for r in rows]


def approve(store: Store, board_id: str, code: str) -> None:
    """Consume the label once, even across concurrent viewers on different boards."""
    with store._edit_board(board_id):
        # Delivery starts at approval. A session can take time to retry its join.
        cutoff = store.max_message_id(board_id)
        row = store._one("UPDATE pairings SET board_id=?, code=NULL WHERE code=? AND board_id IS NULL"
                         " AND expires_at>? AND EXISTS (SELECT 1 FROM identities i"
                         " WHERE i.client=pairings.client AND i.agent=pairings.agent) RETURNING agent",
                         (board_id, code, time.time()))
        if not row:
            raise BoardError("pairing unavailable or expired. Ask the session to retry join_board")
        store.start_cursor(board_id, row["agent"], cutoff)
