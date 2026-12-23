"""Board connections for stable sessions, by local selection or single-use invitation."""

import re
import secrets

from .store import BoardError, Pairing, Store, hash_key


def current(store: Store, client: str | None, agent: str) -> Pairing | None:
    if not client:
        return None
    row = store._one("SELECT board_id, nickname FROM pairings WHERE client=? AND agent=? AND board_id IS NOT NULL",
                     (client, agent))
    return Pairing(client, agent, row["board_id"], row["nickname"]) if row else None


def _validate(store: Store, client: str | None, agent: str, nickname: str) -> tuple[str, str]:
    if not client or store.owner_of(agent) != client:
        raise BoardError("pairing needs a stable session ID. Join with a board key instead")
    nick = nickname.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,15}", nick):
        raise BoardError("choose a short one-word nickname for pairing")
    return client, nick


def invite(store: Store, board_id: str) -> str:
    """Issue a single-use code. Only its digest survives the response."""
    with store._edit_board(board_id):
        code = "hut_" + secrets.token_urlsafe(16)
        store.db.execute("INSERT INTO board_invites (code_hash, board_id) VALUES (?, ?)", (hash_key(code), board_id))
        return code


def _bind(store: Store, board_id: str, client: str, agent: str, nick: str) -> Pairing:
    """Bind and set the initial delivery cutoff in the same transaction as selection."""
    store.db.execute("INSERT INTO pairings (client, agent, nickname, board_id, expires_at) VALUES (?, ?, ?, ?, 0)"
                     " ON CONFLICT (client) DO UPDATE SET agent=excluded.agent, nickname=excluded.nickname,"
                     " board_id=excluded.board_id, code=NULL, expires_at=0", (client, agent, nick, board_id))
    store.start_cursor(board_id, agent, store.max_message_id(board_id))
    return Pairing(client, agent, board_id, nick)


def redeem(store: Store, code: str, client: str | None, agent: str, nickname: str) -> Pairing:
    digest = hash_key(code)
    row = store._one("SELECT board_id FROM board_invites WHERE code_hash=?", (digest,))
    if not row:
        raise BoardError("invalid or already used board code")
    board_id = row["board_id"]
    with store._edit_board(board_id):
        client, nick = _validate(store, client, agent, nickname)
        if not store._one("DELETE FROM board_invites WHERE code_hash=? RETURNING board_id", (digest,)):
            raise BoardError("invalid or already used board code")
        return _bind(store, board_id, client, agent, nick)


def request(store: Store, client: str | None, agent: str, nickname: str, board: str = "") -> Pairing:
    """An explicit join can select an open local board. Ordinary reads only use current()."""
    with store.db.tx():
        client, nick = _validate(store, client, agent, nickname)
        if not board and (grant := current(store, client, agent)):
            return grant
        if store.db.kind != "sqlite":
            raise BoardError("join a shared database with a board code or key")
        if not board:
            # A board creator or original-key session has presence but no saved pairing after a restart.
            prior = store._all("SELECT b.id, b.status FROM presence p JOIN boards b ON b.id=p.board_id"
                               " WHERE p.agent=? AND p.state='active' LIMIT 2", (agent,))
            if prior:
                if len(prior) != 1 or prior[0]["status"] != "open":
                    raise BoardError("cannot resume a unique open board. Pass the exact name or a board code")
                return _bind(store, prior[0]["id"], client, agent, nick)
        matches = store._all("SELECT id FROM boards WHERE status='open' AND (?='' OR name=?) LIMIT 2", (board, board))
        if not matches:
            raise BoardError("no matching open board. Check the exact board name or use a board code")
        if len(matches) > 1:
            raise BoardError("multiple open boards match. Use a board code" if board else
                             "multiple open boards. Pass the exact name in board or use a board code")
        return _bind(store, matches[0]["id"], client, agent, nick)
