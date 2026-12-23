"""Storage for boards, messages, read cursors and distilled memories.

Two backends behind one API:
- SQLite (default): a local file shared by every agent process on this machine. Zero setup.
- Postgres (set a postgresql:// URL): a shared hosted database (Supabase, Neon, RDS, ...), so agents
  on different machines and different people's sessions can share boards.

SQL is written once with `?` placeholders and `INSERT ... RETURNING`, which both backends support;
only the schema and full-text search differ.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

HOME = Path.home() / ".huddlehut"
DEFAULT_SQLITE = HOME / "board.db"
CONFIG_FILE = HOME / "config.json"


def env(name: str) -> str | None:
    """An env var's value, ignoring empty values and unresolved "${...}" placeholders (a plugin
    option the user never set can arrive either way)."""
    v = os.environ.get(name, "").strip()
    return v if v and not v.startswith("${") else None


def setting(name: str) -> str | None:
    try:
        return json.loads(CONFIG_FILE.read_text()).get(name)
    except (OSError, ValueError):
        return None


def database_url() -> str:
    """Env first (HUDDLEHUT_DATABASE_URL; HUDDLEHUT_DB for a SQLite path; the Claude Code plugin's
    database_url option), then ~/.huddlehut/config.json, then the local SQLite file."""
    for var in ("HUDDLEHUT_DATABASE_URL", "HUDDLEHUT_DB", "CLAUDE_PLUGIN_OPTION_DATABASE_URL"):
        if env(var):
            return env(var)
    return setting("database_url") or str(DEFAULT_SQLITE)


def is_postgres(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


MAX_POST_CHARS = 1000
# Each kind has a lifecycle that lets the board summarize itself without a model call:
#   status    one live slot per agent; a new status replaces the old one in views
#   question, blocker, promise   shown until any message replies to them (reply_to); a question also
#             closes when the user answers everyone at once (@all), recorded in answered_by;
#             a promise is something the author owes others ("will post when X is rebuilt")
#   approval  asks the user's go; a decision or withdrawal closes it
#   decision, result, deadend, answer   durable: kept (and eventually summarized)
#   note      chatter: only the newest few are shown
MESSAGE_KINDS = ("status", "decision", "question", "answer", "blocker", "promise", "result", "deadend", "note",
                 "approval")
OPEN_KINDS = ("question", "blocker", "promise", "approval")
# A normal reply closes a question or blocker. It cannot resolve an approval.
_PENDING = ("m.answered_by IS NULL AND (m.kind='approval' OR NOT EXISTS"
            " (SELECT 1 FROM messages r WHERE r.reply_to=m.id))")
DURABLE_KINDS = ("decision", "result", "deadend", "answer")
# Agents guess kind names; mapping beats an error round trip (which costs a whole extra turn).
KIND_ALIASES = {"update": "note", "thinking": "note", "plan": "status", "progress": "status",
                "handoff": "note", "info": "note", "done": "result", "dead_end": "deadend",
                "failed": "deadend", "reply": "answer", "todo": "promise", "will": "promise",
                "commitment": "promise", "owe": "promise"}
IDLE_AFTER = 900  # seconds without activity before an agent shows as idle
TICKET_TTL = 3600  # how long a wake ticket stays good
# The board server's feature level. A server process keeps the code it started with, often for days (the
# Codex app never restarts it), so a change that running sessions only get by restarting raises this:
# servers record their level as they act, and the viewer flags agents on an older one.
# 1: goal tool, entering a board on any tool use, wake tickets, reach notes, milestone reminders.
# 2: one agent per conversation: Codex names its thread on every call, and the Codex app shares one server.
# 3: approval requests and decide().
# 4: quiet wake instructions and inbox reads after a server restart.
# 5: targeted delivery, milestone dependencies and independent review.
# 6: coordinator handoffs, agent goals and replacement of pending submissions.
# 7: viewer pairing, role-specific handoffs and cursor-safe message lookups.
# 8: one list of coordinators for handoffs, goals and approvals.
# 9: coordinators can reassign open work before an agent departs.
# 10: vacant assignments, shared coordinator notices and task discussions.
# 11: coordinator availability and approval requests for goal deletion.
# 12: requesters can withdraw obsolete approvals.
# 13: local board selection and directed agent inboxes.
# 14: owners and reviewers can mark the milestone they are working on.
SERVER_LEVEL = 14
SESSION_TIMEOUT = float(os.environ.get("HUDDLEHUT_SESSION_TIMEOUT_DAYS", "3")) * 86400  # then it's ended

CUTE_NAMES = ("mochi", "pebble", "sprout", "biscuit", "dumpling", "noodle", "pickle", "waffle", "acorn", "button",
              "pudding", "peanut", "clover", "maple", "tofu", "fig", "nugget", "bean", "muffin", "sesame", "truffle",
              "pumpkin", "marble", "puffin", "otter", "bramble", "cocoa", "juniper", "kiwi", "toffee", "pretzel", "minnow")
USER = "user"  # author id of everything the human posts (from the viewer, or as the user)
COORDINATORS = "@coordinators"
RESERVED_NICKNAMES = {"all", "everyone", "everybody", "agents", "team", "agent", "user", "me", "you",
                      "codex", "claude", "claude-code"}


ASKS_USER = re.compile(
    r"\b(?:waiting (?:on|for) (?:you|your)|your call\b|(?:need|awaiting|want|waiting for) your (?:answer|go-ahead|ok|decision)|"
    r"let me know|when you(?:'re| are) ready|"
    r"up to you|should i\b|want me to\b|do you want\b|would you like\b|which (?:one|option|do you)\b|"
    r"(?:just )?say [\"“'][^\"”']{1,30}[\"”']|^\W*say \w+|when you (?:want|need|decide|get a chance))",
    re.I,
)


def choice_ask(reply: str, limit: int = 500) -> bool:
    """Keep only short, standalone choice questions. Avoid loading Markdown on routine stops."""
    if len(reply) > limit or "?" not in reply or reply.count("\n") < 2:
        return False
    from .post_markdown import question_choices

    return bool(question_choices(reply, session=True))


def ask_tail(reply: str, limit: int = 500) -> str:
    """The part of a reply that asks the user something: its last paragraph (with the one before it
    when the last is very short), trimmed at a sentence boundary rather than mid-word."""
    if choice_ask(reply, limit):
        return reply.strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", reply.strip()) if p.strip()]
    tail = paras[-1] if paras else reply.strip()
    if len(tail) < 80 and len(paras) > 1 and len(paras[-2]) <= 240:  # short ask: add a short lead-in
        tail = paras[-2] + "\n\n" + tail
    if len(tail) > limit:
        cut = tail[-limit:]
        m = re.search(r"(?<=[.!?:])\s+", cut)
        tail = cut[m.end():] if m and m.end() < len(cut) // 2 else "…" + cut.split(" ", 1)[-1]
    # keep just the sentences that ask; the context around them is for the session, not the pin
    sentences = re.split(r"(?<=[.!?])\s+", tail.replace("\n", " "))
    asks = [x for x in sentences if x.rstrip(" *_`").endswith("?") or ASKS_USER.search(x)]
    return " ".join(asks) if asks else tail


def short_id(agent: str) -> str:
    base, _, tag = agent.rpartition("-")
    return tag if base and re.fullmatch(r"[0-9a-f]{4}", tag) else agent


def _snip(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def short_model(model: str | None) -> str:
    """claude-opus-5-5 -> opus 5.5, claude-sonnet-5-5 -> sonnet 5.5; others as given."""
    if not model:
        return ""
    m = re.sub(r"^(?:anthropic[./])?claude-", "", model.strip().lower())
    m = re.sub(r"-(\d+)-(\d+)(?:-\d{8})?$", r" \1.\2", m)
    return re.sub(r"-(\d+)$", r" \1", m) if m != model.lower() else model


def tool_of(agent: str) -> str:
    """The client an agent id came from: "claude-code-3f2a" -> "claude-code"."""
    base, _, tag = agent.rpartition("-")
    return base if base and re.fullmatch(r"[0-9a-f]{4}", tag) else agent


def default_nickname(agent: str, taken=()) -> str:
    """A cute name picked from the agent id, skipping names already used on the board."""
    start = int(hashlib.sha1(agent.encode()).hexdigest(), 16) % len(CUTE_NAMES)
    for i in range(len(CUTE_NAMES)):
        name = CUTE_NAMES[(start + i) % len(CUTE_NAMES)]
        if name not in taken:
            return name
    n = 2
    while f"{CUTE_NAMES[start]}{n}" in taken:
        n += 1
    return f"{CUTE_NAMES[start]}{n}"

_BOARD_COLS = """
    id            TEXT PRIMARY KEY,
    key_hash      TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    project       TEXT NOT NULL,
    goal          TEXT NOT NULL DEFAULT '',
    created_by    TEXT NOT NULL,
    created_at    {real} NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',
    closed_by     TEXT,
    closed_at     {real},
    outcome       TEXT,
    distill_status TEXT,
    distill_error TEXT,
    summary       TEXT,
    summary_through BIGINT NOT NULL DEFAULT 0,
    compact_lock  {real},
    compact_error TEXT
"""

_WAKE_DELIVERIES = """CREATE TABLE IF NOT EXISTS wake_deliveries (
    board_id TEXT NOT NULL, reader TEXT NOT NULL, message_id BIGINT NOT NULL,
    PRIMARY KEY (board_id, reader, message_id))"""

_COORDINATOR_INBOX = """CREATE TABLE IF NOT EXISTS coordinator_inbox (
    board_id TEXT NOT NULL, agent TEXT NOT NULL, message_id BIGINT NOT NULL, reminder INTEGER NOT NULL,
    PRIMARY KEY (board_id, agent, message_id))"""

_PAIRINGS = """CREATE TABLE IF NOT EXISTS pairings (
    client TEXT PRIMARY KEY, agent TEXT NOT NULL, nickname TEXT NOT NULL, code TEXT UNIQUE,
    expires_at DOUBLE PRECISION NOT NULL, board_id TEXT REFERENCES boards(id))"""

_INVITES = """CREATE TABLE IF NOT EXISTS board_invites (
    code_hash TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id))"""

_DELIVERY_COLS = ("delivery TEXT NOT NULL DEFAULT 'auto'", "target TEXT", "thread_id BIGINT", "parent_id BIGINT",
                  "goal_deletion TEXT", "approved INTEGER")
_THREAD_INDEX = "CREATE INDEX IF NOT EXISTS messages_thread ON messages(board_id, thread_id, id) WHERE thread_id IS NOT NULL"
_UNDECIDED = "kind='approval' AND answered_by IS NULL"
_APPROVAL_INDEX = "CREATE INDEX IF NOT EXISTS approval_requests ON messages(board_id, author, answered_by) WHERE kind='approval'"
# A self-reference retires the request without fabricating an approval or a denial.
_WITHDRAW = f"UPDATE messages SET answered_by=id, goal_deletion=NULL, delivery='update' WHERE {_UNDECIDED}"
_OLD_REPLY = "reply_to IS NOT NULL AND thread_id IS NULL AND (author<>'huddlehut' OR target IS NULL)"
_OLD_REPLY_INDEX = ("CREATE INDEX IF NOT EXISTS messages_unthreaded ON messages(reply_to)"
                    " WHERE reply_to IS NOT NULL AND thread_id IS NULL")
_AGENT_COLS = ("coordinator_notice BIGINT", "objective TEXT", "goal_notice BIGINT", "goal_read_at DOUBLE PRECISION",
               "working INTEGER NOT NULL DEFAULT 0")
_TASK_COLS = ("owner TEXT", "reviewer TEXT", "configured_by TEXT", "depends_on TEXT NOT NULL DEFAULT '[]'", "discussion_id BIGINT",
              "self_assigned_after BIGINT", "started_by TEXT",
              "revision INTEGER NOT NULL DEFAULT 0", "notice_id BIGINT", "vacated_owner TEXT", "vacated_reviewer TEXT")
_REVIEWS = """CREATE TABLE IF NOT EXISTS milestone_reviews (
    milestone_id BIGINT NOT NULL REFERENCES milestones(id) ON DELETE CASCADE, revision INTEGER NOT NULL,
    submitted_by TEXT NOT NULL, submitted_at DOUBLE PRECISION NOT NULL, submission TEXT NOT NULL,
    reviewer TEXT NOT NULL, reviewed_by TEXT, reviewed_at DOUBLE PRECISION, approved INTEGER, feedback TEXT,
    invalidated_at DOUBLE PRECISION, PRIMARY KEY (milestone_id, revision))"""

SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS boards ({_BOARD_COLS.format(real="REAL")});
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id   TEXT NOT NULL REFERENCES boards(id),
    author     TEXT NOT NULL,
    kind       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at REAL NOT NULL,
    reply_to   INTEGER,
    answered_by INTEGER,
    {", ".join(_DELIVERY_COLS)}
);
CREATE INDEX IF NOT EXISTS messages_board ON messages(board_id, id);
CREATE TABLE IF NOT EXISTS cursors (
    board_id TEXT NOT NULL, reader TEXT NOT NULL, last_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (board_id, reader)
);
{_WAKE_DELIVERIES};
{_COORDINATOR_INBOX};
{_PAIRINGS};
{_INVITES};
CREATE TABLE IF NOT EXISTS presence (
    board_id TEXT NOT NULL, agent TEXT NOT NULL, seen_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'active', cwd TEXT, toplevel TEXT, branch TEXT, nickname TEXT, model TEXT,
    waiting TEXT, waiting_at REAL, level INTEGER, {", ".join(_AGENT_COLS)},
    PRIMARY KEY (board_id, agent)
);
CREATE TABLE IF NOT EXISTS claims (
    board_id TEXT NOT NULL, toplevel TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, agent TEXT NOT NULL,
    since REAL NOT NULL, locked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (board_id, toplevel, path)
);
CREATE TABLE IF NOT EXISTS identities (
    client TEXT PRIMARY KEY, agent TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wake_tickets (
    token TEXT PRIMARY KEY, board_id TEXT NOT NULL, agent TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS milestones (
    id INTEGER PRIMARY KEY AUTOINCREMENT, board_id TEXT NOT NULL REFERENCES boards(id), text TEXT NOT NULL,
    position REAL NOT NULL, created_by TEXT NOT NULL, created_at REAL NOT NULL, done_by TEXT, done_at REAL,
    {", ".join(_TASK_COLS)}
);
{_REVIEWS};
CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    board_id      TEXT NOT NULL REFERENCES boards(id),
    project       TEXT NOT NULL,
    title         TEXT NOT NULL,
    technique     TEXT NOT NULL,
    when_to_apply TEXT NOT NULL,
    tags          TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    title, technique, when_to_apply, tags, project,
    content='memories', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, title, technique, when_to_apply, tags, project)
    VALUES (new.id, new.title, new.technique, new.when_to_apply, new.tags, new.project);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, title, technique, when_to_apply, tags, project)
    VALUES ('delete', old.id, old.title, old.technique, old.when_to_apply, old.tags, old.project);
END;
"""

POSTGRES_SCHEMA = [
    f"CREATE TABLE IF NOT EXISTS boards ({_BOARD_COLS.format(real='DOUBLE PRECISION')})",
    """CREATE TABLE IF NOT EXISTS messages (
        id BIGSERIAL PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id), author TEXT NOT NULL,
        kind TEXT NOT NULL, content TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, reply_to BIGINT)""",
    "CREATE INDEX IF NOT EXISTS messages_board ON messages(board_id, id)",
    "CREATE INDEX IF NOT EXISTS messages_reply ON messages(reply_to)",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS answered_by BIGINT",
    *(f"ALTER TABLE messages ADD COLUMN IF NOT EXISTS {col}" for col in _DELIVERY_COLS),
    _THREAD_INDEX, _OLD_REPLY_INDEX, _APPROVAL_INDEX,
    """CREATE TABLE IF NOT EXISTS cursors (
        board_id TEXT NOT NULL, reader TEXT NOT NULL, last_id BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (board_id, reader))""",
    _WAKE_DELIVERIES,
    _COORDINATOR_INBOX,
    _PAIRINGS,
    _INVITES,
    """CREATE TABLE IF NOT EXISTS presence (
        board_id TEXT NOT NULL, agent TEXT NOT NULL, seen_at DOUBLE PRECISION NOT NULL,
        state TEXT NOT NULL DEFAULT 'active', cwd TEXT, toplevel TEXT, branch TEXT, nickname TEXT, model TEXT,
        waiting TEXT, waiting_at DOUBLE PRECISION, level INTEGER,
        PRIMARY KEY (board_id, agent))""",
    "ALTER TABLE presence ADD COLUMN IF NOT EXISTS waiting TEXT",
    "ALTER TABLE presence ADD COLUMN IF NOT EXISTS level INTEGER",
    *(f"ALTER TABLE presence ADD COLUMN IF NOT EXISTS {col}" for col in _AGENT_COLS),
    "ALTER TABLE presence ADD COLUMN IF NOT EXISTS waiting_at DOUBLE PRECISION",
    "ALTER TABLE presence ADD COLUMN IF NOT EXISTS nickname TEXT",
    "ALTER TABLE presence ADD COLUMN IF NOT EXISTS model TEXT",
    """CREATE TABLE IF NOT EXISTS claims (
        board_id TEXT NOT NULL, toplevel TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, agent TEXT NOT NULL,
        since DOUBLE PRECISION NOT NULL, locked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (board_id, toplevel, path))""",
    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS locked INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS identities (
        client TEXT PRIMARY KEY, agent TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS wake_tickets (
        token TEXT PRIMARY KEY, board_id TEXT NOT NULL, agent TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS milestones (
        id BIGSERIAL PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id), text TEXT NOT NULL,
        position DOUBLE PRECISION NOT NULL, created_by TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
        done_by TEXT, done_at DOUBLE PRECISION)""",
    *(f"ALTER TABLE milestones ADD COLUMN IF NOT EXISTS {col}" for col in _TASK_COLS),
    _REVIEWS,
    """CREATE TABLE IF NOT EXISTS memories (
        id BIGSERIAL PRIMARY KEY, board_id TEXT NOT NULL REFERENCES boards(id), project TEXT NOT NULL,
        title TEXT NOT NULL, technique TEXT NOT NULL, when_to_apply TEXT NOT NULL,
        tags TEXT NOT NULL DEFAULT '', created_at DOUBLE PRECISION NOT NULL,
        search tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', tags), 'A') ||
            setweight(to_tsvector('english', when_to_apply), 'B') ||
            setweight(to_tsvector('english', technique), 'B') ||
            setweight(to_tsvector('english', project), 'C')) STORED)""",
    "CREATE INDEX IF NOT EXISTS memories_search ON memories USING GIN (search)",
]


class BoardError(Exception):
    """A user-facing error (bad key, closed board, ...)."""


# ---- backends ---------------------------------------------------------------


class _Sqlite:
    kind = "sqlite"

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        # Switching to WAL can return SQLITE_BUSY without consulting the busy handler when
        # several sessions start at once, so retry it (and the schema setup) briefly.
        for attempt in range(50):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.executescript(SQLITE_SCHEMA)
                self._migrate()
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 49:
                    raise
                time.sleep(0.1)

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created."""
        columns = {}
        for table, col, ddl in (
            ("boards", "summary", "summary TEXT"),
            ("boards", "summary_through", "summary_through INTEGER NOT NULL DEFAULT 0"),
            ("boards", "compact_lock", "compact_lock REAL"),
            ("boards", "compact_error", "compact_error TEXT"),
            ("messages", "reply_to", "reply_to INTEGER"),
            ("messages", "answered_by", "answered_by INTEGER"),
            *(("messages", col.split()[0], col) for col in _DELIVERY_COLS),
            *(("milestones", col.split()[0], col) for col in _TASK_COLS),
            ("claims", "locked", "locked INTEGER NOT NULL DEFAULT 0"),
            ("presence", "nickname", "nickname TEXT"),
            ("presence", "model", "model TEXT"),
            ("presence", "waiting", "waiting TEXT"),
            ("presence", "waiting_at", "waiting_at REAL"),
            ("presence", "level", "level INTEGER"),
            *(("presence", col.split()[0], col) for col in _AGENT_COLS),
        ):
            if table not in columns:
                columns[table] = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in columns[table]:
                try:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
                except sqlite3.OperationalError as e:  # another process added it first
                    if "duplicate column" not in str(e):
                        raise
        self.conn.execute("CREATE INDEX IF NOT EXISTS messages_reply ON messages(reply_to)")
        self.conn.execute(_THREAD_INDEX)
        self.conn.execute(_APPROVAL_INDEX)
        self.conn.execute(_OLD_REPLY_INDEX)
        self._rebuild_claims_if_stale()

    def _rebuild_claims_if_stale(self) -> None:
        """A pre-release build created claims with PRIMARY KEY (board_id, path); claims are now per
        checkout. Rebuild that table in place, keeping its rows (they're short-lived anyway)."""
        def pk():
            rows = sorted((r for r in self.conn.execute("PRAGMA table_info(claims)") if r["pk"]), key=lambda r: r["pk"])
            return [r["name"] for r in rows]

        if pk() in ([], ["board_id", "toplevel", "path"]):
            return
        with self.tx():
            if pk() == ["board_id", "toplevel", "path"]:
                return  # another process rebuilt it while we waited for the lock
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(claims)")}
            locked = "COALESCE(locked, 0)" if "locked" in cols else "0"
            self.conn.execute("ALTER TABLE claims RENAME TO claims_stale")
            self.conn.execute(
                "CREATE TABLE claims (board_id TEXT NOT NULL, toplevel TEXT NOT NULL DEFAULT '', path TEXT NOT NULL,"
                " agent TEXT NOT NULL, since REAL NOT NULL, locked INTEGER NOT NULL DEFAULT 0,"
                " PRIMARY KEY (board_id, toplevel, path))"
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO claims (board_id, toplevel, path, agent, since, locked)"
                f" SELECT board_id, COALESCE(toplevel, ''), path, agent, since, {locked} FROM claims_stale"
            )
            self.conn.execute("DROP TABLE claims_stale")

    def execute(self, sql: str, args=()):
        return self.conn.execute(sql, args)

    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise


class _Postgres:
    kind = "postgres"

    def __init__(self, url: str):
        import psycopg

        self._psycopg = psycopg
        self.url = url
        self._connect()

    @contextmanager
    def initialize(self):
        # Another opener's ALTER TABLE can deadlock with data upgrades even if every column exists.
        with self.conn.transaction():
            self.conn.execute("SELECT pg_advisory_xact_lock(7362516)")
            for ddl in POSTGRES_SCHEMA:
                self.conn.execute(ddl)
            yield

    def _connect(self) -> None:
        from psycopg.rows import dict_row

        # prepare_threshold=None: no server-side prepared statements, so transaction-mode poolers
        # (Supabase's pooler on port 6543) work too.
        self.conn = self._psycopg.connect(
            self.url, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=10
        )

    def execute(self, sql: str, args=()):
        sql = sql.replace("?", "%s")
        try:
            return self.conn.execute(sql, args)
        except self._psycopg.OperationalError:
            # Long-lived MCP servers outlive idle connections (pooler/server timeouts): reconnect once.
            if self.conn.closed or self.conn.broken:
                self._connect()
                return self.conn.execute(sql, args)
            raise

    @contextmanager
    def tx(self):
        with self.conn.transaction():
            yield


# ---- records ----------------------------------------------------------------


@dataclass(frozen=True)
class Pairing:
    """Internal session binding. Public board IDs and matching codes do not confer access."""
    client: str
    agent: str
    board_id: str
    nickname: str


@dataclass(frozen=True)
class GuestCoordinator:
    """A single authenticated guest action. Never persist guest grants as local appointments."""
    board_id: str
    nickname: str


@dataclass
class Board:
    id: str
    name: str
    project: str
    goal: str
    created_by: str
    created_at: float
    status: str
    closed_by: str | None
    closed_at: float | None
    outcome: str | None
    distill_status: str | None
    distill_error: str | None
    summary: str | None = None
    summary_through: int = 0
    compact_lock: float | None = None
    compact_error: str | None = None

    def to_dict(self) -> dict:
        """Metadata for clients; the summary itself is returned separately by join."""
        hidden = {"summary", "compact_lock"}
        return {k: v for k, v in self.__dict__.items() if k not in hidden}


@dataclass
class Message:
    id: int
    board_id: str
    author: str
    kind: str
    content: str
    created_at: float
    reply_to: int | None = None
    delivery: str = "auto"
    target: str | None = None
    thread_id: int | None = None
    parent_id: int | None = None
    goal_deletion: str | None = None
    answered_by: int | None = None
    approved: int | None = None

    @property
    def approval_status(self) -> str | None:
        if self.kind != "approval" or self.answered_by is None:
            return None
        if self.answered_by == self.id:
            return "withdrawn"
        if self.approved is None:  # Older servers only recorded the decision's post ID.
            return "decided"
        return "approved" if self.approved else "denied"


def fmt_message(m: Message, context: str = "", name: str | None = None) -> str:
    """One line per message; `note` is the unmarked default kind. name: the author's nickname."""
    kind = "" if m.kind == "note" else "/" + m.kind
    if status := m.approval_status:
        kind += f" ({status})" if m.answered_by == m.id else f" ({status} in #{m.answered_by})"
    reply = f" re #{m.reply_to}" + (f" ({context})" if context else "") if m.reply_to else ""
    if m.thread_id and m.thread_id != m.reply_to:
        reply += f" in #{m.thread_id}"
    return f"#{m.id} {name or m.author}{kind}{reply}: {m.content}"


def fmt_messages(msgs: list[Message]) -> str:
    return "\n".join(fmt_message(m) for m in msgs)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.strip().encode()).hexdigest()


_BOARD_FIELDS = set(Board.__dataclass_fields__)
_MESSAGE_FIELDS = set(Message.__dataclass_fields__)


def _board(row) -> Board:
    return Board(**{k: row[k] for k in row.keys() if k in _BOARD_FIELDS})


def _message(row) -> Message:
    return Message(**{k: row[k] for k in row.keys() if k in _MESSAGE_FIELDS})


# ---- store ------------------------------------------------------------------


class Store:
    def __init__(self, url: Path | str | None = None):
        self.url = str(url) if url else database_url()
        self.path = self.url  # older name; threads pass this to open their own connection
        self.db = _Postgres(self.url) if is_postgres(self.url) else _Sqlite(self.url)
        with self.db.initialize() if self.db.kind == "postgres" else nullcontext():
            self._upgrade_coordinators()
            self._upgrade_approvals()
            self._upgrade_vacancies()
            self._upgrade_threads()

    def _upgrade_threads(self):
        if not self._one(f"SELECT 1 FROM messages WHERE {_OLD_REPLY} LIMIT 1"):
            return
        # Walk each missing reply once. Increasing IDs rule out cycles. A handoff starts its own
        # discussion because its link to a coordinator appointment only manages notifications.
        self.db.execute(
            f"WITH RECURSIVE old AS NOT MATERIALIZED (SELECT id, board_id, reply_to FROM messages WHERE {_OLD_REPLY}),"
            " tree(id, board_id, root) AS ("
            " SELECT m.id, m.board_id, COALESCE(p.thread_id, p.id) FROM old m JOIN messages p ON p.id=m.reply_to"
            " WHERE p.board_id=m.board_id AND p.id<m.id AND (p.reply_to IS NULL OR p.thread_id IS NOT NULL"
            " OR (p.author='huddlehut' AND p.target IS NOT NULL))"
            " UNION ALL SELECT m.id, m.board_id, t.root FROM tree t JOIN old m ON m.reply_to=t.id"
            " WHERE m.board_id=t.board_id AND m.id>t.id)"
            " UPDATE messages AS m SET thread_id=t.root FROM tree t WHERE m.id=t.id AND m.thread_id IS NULL")

    def _one(self, sql: str, args=()):
        return self.db.execute(sql, args).fetchone()

    def _all(self, sql: str, args=()) -> list:
        return list(self.db.execute(sql, args))

    # ---- boards -----------------------------------------------------------

    def create_board(self, name: str, project: str, created_by: str, goal: str = "") -> tuple[Board, str]:
        """Create a board. Returns (board, key). The key is only shown once; we store its hash."""
        board_id = "b_" + secrets.token_hex(4)
        key = f"brd_{secrets.token_urlsafe(24)}"
        self.db.execute(
            "INSERT INTO boards (id, key_hash, name, project, goal, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (board_id, hash_key(key), name.strip(), project.strip(), goal.strip(), created_by, time.time()),
        )
        return self.get_board(board_id), key

    def rename_board(self, board_id: str, name: str) -> Board:
        """Change a board's display name, including after it closes."""
        name = name.strip()
        if not name:
            raise BoardError("enter a board name")
        row = self._one("UPDATE boards SET name=? WHERE id=? RETURNING *", (name, board_id))
        if not row:
            raise BoardError(f"no board {board_id}")
        return _board(row)

    def get_board(self, board_id: str) -> Board:
        row = self._one("SELECT * FROM boards WHERE id = ?", (board_id,))
        if not row:
            raise BoardError(f"no board {board_id}")
        return _board(row)

    def board_for_key(self, key: str | Pairing) -> Board:
        if isinstance(key, Pairing):
            row = self._one("SELECT b.* FROM boards b JOIN pairings p ON p.board_id=b.id"
                            " JOIN identities i ON i.client=p.client AND i.agent=p.agent"
                            " WHERE p.client=? AND p.agent=? AND b.id=?", (key.client, key.agent, key.board_id))
            if not row:
                raise BoardError("pairing ended. Call join_board with your nickname to reconnect")
            return _board(row)
        row = self._one("SELECT * FROM boards WHERE key_hash = ?", (hash_key(key),))
        if not row:
            raise BoardError("invalid board key")
        return _board(row)

    def list_boards(self, project: str | None = None, status: str | None = "open") -> list[Board]:
        """Board metadata only (never keys) — lets an agent see that a board exists and ask for its key."""
        sql, args = "SELECT * FROM boards WHERE 1=1", []
        if project:
            sql += " AND project = ?"
            args.append(project)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return [_board(r) for r in self._all(sql + " ORDER BY created_at DESC", args)]

    def close_board(self, key: str | Pairing, closed_by: str, outcome: str = "") -> Board:
        return self.close_board_by_id(self.board_for_key(key).id, closed_by, outcome)

    def close_board_by_id(self, board_id: str, closed_by: str, outcome: str = "") -> Board:
        """Close a board you already resolved (the viewer knows ids, not keys)."""
        with self.db.tx():
            row = self._one(
                "UPDATE boards SET status='closed', closed_by=?, closed_at=?, outcome=?, distill_status='pending'"
                " WHERE id=? AND status='open' RETURNING *",
                (closed_by, time.time(), outcome.strip(), board_id),
            )
            if not row:
                raise BoardError(f"board {self.get_board(board_id).id} is already closed")
            self.db.execute("DELETE FROM claims WHERE board_id=?", (board_id,))
            self.db.execute("DELETE FROM pairings WHERE board_id=?", (board_id,))
            self.db.execute("DELETE FROM board_invites WHERE board_id=?", (board_id,))
            self.db.execute("UPDATE presence SET waiting=NULL, waiting_at=NULL WHERE board_id=?", (board_id,))
            self.db.execute(_WITHDRAW + " AND board_id=?", (board_id,))
            return _board(row)

    def reopen_board(self, key: str | Pairing, reopened_by: str) -> Board:
        """Spin a closed board back up. Its history is kept; closing again re-distills it."""
        board = self.board_for_key(key)
        if board.status == "open":
            raise BoardError(f"board {board.id} is already open")
        self.db.execute(
            "UPDATE boards SET status='open', closed_by=NULL, closed_at=NULL, distill_status=NULL, distill_error=NULL"
            " WHERE id=?",
            (board.id,),
        )
        self.db.execute(
            "INSERT INTO messages (board_id, author, kind, content, created_at) VALUES (?, ?, 'note', ?, ?)",
            (board.id, reopened_by, f"[board reopened by {reopened_by}]", time.time()),
        )
        return self.get_board(board.id)

    def stale_pending_boards(self, closed_before: float) -> list[str]:
        rows = self._all(
            "SELECT id FROM boards WHERE status='closed' AND distill_status='pending' AND closed_at < ?",
            (closed_before,),
        )
        return [r["id"] for r in rows]

    # ---- compaction -------------------------------------------------------

    def claim_compaction(self, board_id: str, stale_after: float = 300) -> bool:
        """Only one process compacts a board at a time; a stuck claim expires after stale_after seconds."""
        now = time.time()
        cur = self.db.execute(
            "UPDATE boards SET compact_lock=? WHERE id=? AND (compact_lock IS NULL OR compact_lock < ?)",
            (now, board_id, now - stale_after),
        )
        return cur.rowcount == 1

    def save_summary(self, board_id: str, summary: str, through_id: int) -> None:
        # Never move the cutoff backwards if a slower compaction finishes after a newer one.
        self.db.execute(
            "UPDATE boards SET summary=?, summary_through=?, compact_lock=NULL, compact_error=NULL"
            " WHERE id=? AND summary_through <= ?",
            (summary, through_id, board_id, through_id),
        )
        self.db.execute("UPDATE boards SET compact_lock=NULL WHERE id=?", (board_id,))

    def release_compaction(self, board_id: str, error: str | None = None) -> None:
        """On error the lock is left in place as a cooldown (it expires like a stale claim),
        so a failing compaction isn't retried on every join."""
        lock = time.time() if error else None
        self.db.execute("UPDATE boards SET compact_lock=?, compact_error=? WHERE id=?", (lock, error, board_id))

    def messages_between(self, board_id: str, after_id: int, through_id: int | None = None) -> list[Message]:
        sql, args = "SELECT * FROM messages WHERE board_id=? AND id>?", [board_id, after_id]
        if through_id is not None:
            sql += " AND id<=?"
            args.append(through_id)
        return [_message(r) for r in self._all(sql + " ORDER BY id", args)]

    def set_distill_status(self, board_id: str, status: str, error: str | None = None) -> None:
        self.db.execute("UPDATE boards SET distill_status=?, distill_error=? WHERE id=?", (status, error, board_id))

    # ---- messages ---------------------------------------------------------

    def discussion_id(self, board_id, *, thread=None, task=None):
        """Resolve a comment to its root. A task may not have a discussion yet."""
        if thread is not None and task is not None:
            raise BoardError("choose a thread or a task")
        if task is not None:
            if type(task) is not int or not 0 < task < 2**63:
                raise BoardError("expected a positive milestone id")
            row = self._one("SELECT discussion_id FROM milestones WHERE board_id=? AND id=?", (board_id, task))
            if not row:
                raise BoardError(f"no milestone m{task} on this board")
            return row["discussion_id"]
        if type(thread) is not int or not 0 < thread < 2**63:
            raise BoardError("expected a positive message id")
        sql = f"SELECT id, thread_id, ({_OLD_REPLY}) AS legacy FROM messages WHERE board_id=? AND id=?"
        row = self._one(sql, (board_id, thread))
        if not row:
            raise BoardError(f"no message #{thread} on this board")
        # An older process can still post an answer. Never make that answer a second root.
        if row["legacy"]:
            self._upgrade_threads()
            row = self._one(sql, (board_id, thread))
        return row["thread_id"] or row["id"]

    def post(self, key: str | Pairing, author: str, content: str, kind: str = "note", reply_to: int | None = None, *,
             delivery: str = "auto", target: str | None = None, thread=None, task=None) -> Message:
        return self.post_to(self.board_for_key(key), author, content, kind, reply_to, delivery=delivery,
                            target=target, thread=thread, task=task)

    def post_to(self, board: Board | str, author: str, content: str, kind: str = "note",
                reply_to: int | None = None, *, delivery: str = "auto", target: str | None = None,
                thread: int | None = None, task: int | None = None) -> Message:
        """Post to a board you already resolved (hooks know the board id, not the key)."""
        if isinstance(board, str):
            board = self.get_board(board)
        if board.status != "open":
            raise BoardError(f"board {board.id} is closed; it is read-only")
        if sum(x is not None for x in (thread, task, reply_to)) > 1:
            raise BoardError("choose only one of task, thread, or reply_to")
        if task is not None:
            # Two agents starting the same discussion must agree on its first post.
            with self._edit_board(board.id):
                root = self.discussion_id(board.id, task=task)
                msg = self.post_to(board, author, content, kind, thread=root, delivery=delivery, target=target)
                if not root:
                    self.db.execute("UPDATE milestones SET discussion_id=? WHERE id=?", (msg.id, task))
                return msg
        parent = thread if thread is not None else reply_to
        if parent is not None:
            thread = self.discussion_id(board.id, thread=parent)
            if reply_to is not None and author == "huddlehut" and target is not None:
                thread = None  # Legacy appointment link, not a discussion reply.
        # A nested comment keeps its direct parent without resolving the parent's request.
        parent_id = parent if reply_to is None and parent != thread else None
        kind = KIND_ALIASES.get(kind.strip().lower(), kind.strip().lower())
        if kind not in MESSAGE_KINDS:
            kind = "note"
        if not content.strip():
            raise BoardError("empty message")
        if delivery not in ("auto", "fyi", "update", "action"):
            raise BoardError("delivery must be auto, fyi, update or action")
        if kind == "approval" and delivery in ("fyi", "update"):
            raise BoardError("approval requests need auto or action delivery")
        if target is not None:
            if delivery != "action" or not isinstance(target, str) or not target:
                raise BoardError("target requires an action and a board member id")
            group = target == COORDINATORS and author == "huddlehut"
            if not group and target not in (USER, board.created_by) and target not in self.labels(board.id):
                raise BoardError("target is not on this board")
        elif delivery == "action":
            from .mentions import has_action_recipient

            if not has_action_recipient(self, board.id, content):
                raise BoardError("action needs a board recipient, e.g. @name or @all")
        from .post_markdown import has_structured_markdown, post_prose
        from .tidy import tidy

        conflicts: list = []
        if has_structured_markdown(content):
            if kind == "status":
                top = (self.presence(board.id).get(author) or {}).get("toplevel")
                conflicts = self._claim_post_paths(board.id, author, post_prose(content), top)
        else:
            content = tidy(content)  # "474 pass, ruff+mypy clean" -> "tests pass"
            content, conflicts = self._quiet_files(board, author, kind, content)
            content = content.strip()
        if len(content) > MAX_POST_CHARS:
            raise BoardError(
                f"{len(content)} chars, max {MAX_POST_CHARS}. Summarize and point to files instead of pasting."
            )
        row = self._one(
            "INSERT INTO messages (board_id, author, kind, content, created_at, reply_to, delivery, target, thread_id, parent_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (board.id, author, kind, content, time.time(), reply_to, delivery, target, thread, parent_id),
        )
        m = self.get_message(row["id"])
        m.conflicts = conflicts  # files named in a status that someone else holds
        return m

    def _claim_post_paths(self, board_id: str, author: str, prose: str, top: str | None) -> list:
        from .claims import normalize, owned_paths

        paths = list(dict.fromkeys(normalize(path, top) for path in owned_paths(prose)))
        return self.claim(board_id, author, paths, top) if paths else []

    def _quiet_files(self, board: Board, author: str, kind: str, content: str) -> tuple[str, list]:
        """Keep file names out of posts; the inventory already shows who works on what.
        - any post: 'changed: a.py, b.py' lists are dropped
        - status: files it says it owns ("own src/parser/*") are claimed into the inventory
        - status and note: the author's own claimed files are dropped
        Files someone else holds stay in the text, since there the name is information."""
        from .claims import normalize, overlap, strip_file_lists, strip_paths
        from .tidy import INLINE_CODE

        # Keep literal code intact when applying the file-inventory rules to surrounding prose.
        marker = "\x01"
        while marker in content:
            marker += "\x01"
        code: list[str] = []

        def hide_code(match: re.Match) -> str:
            code.append(match.group())
            return f"{marker}{len(code) - 1}{marker}"

        text = strip_file_lists(INLINE_CODE.sub(hide_code, content))
        conflicts: list = []
        if kind in ("status", "note"):
            top = (self.presence(board.id).get(author) or {}).get("toplevel")
            if kind == "status":
                conflicts = self._claim_post_paths(board.id, author, text, top)
            own = [c["path"] for c in self.claims(board.id) if c["agent"] == author]
            if own:
                text = strip_paths(text, lambda p: any(overlap(normalize(p, top), o) for o in own))
        if code:
            text = re.sub(rf"{marker}(\d+){marker}", lambda m: code[int(m[1])], text)
        if text.strip() != content.strip() and len(text.strip(" .,;:")) < 3:
            text = "working"  # the whole post was file names (a short post like "42" or "ok" stays)
        return text, conflicts

    def get_message(self, message_id: int) -> Message:
        row = self._one("SELECT * FROM messages WHERE id=?", (message_id,))
        if row is None:
            raise BoardError(f"no message #{message_id}")
        return _message(row)

    def messages_by_id(self, board_id: str, ids) -> list[Message]:
        """Look up board evidence in caller order, without touching the delivery cursor."""
        ordered = dict.fromkeys(ids)
        found = {}
        for batch in batched(ordered, 500):
            marks = ",".join("?" * len(batch))
            rows = self._all(f"SELECT * FROM messages WHERE board_id=? AND id IN ({marks})", (board_id, *batch))
            found.update((row["id"], _message(row)) for row in rows)
        return [found[mid] for mid in ordered if mid in found]

    def thread(self, board_id: str, message_id: int, *, limit: int = 50, before: int = 0) -> dict:
        """Read a discussion from any member post. The cursor is exclusive and never marks messages read."""
        if type(message_id) is not int or not 0 < message_id < 2**63:
            raise BoardError("expected a positive message id")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise BoardError("limit must be between 1 and 100")
        if type(before) is not int or not 0 <= before < 2**63:
            raise BoardError("before must be a nonnegative message id")
        self._upgrade_threads()
        # One snapshot keeps the full count and the page consistent if a reply arrives during the read.
        cutoff = " AND id<?" if before else ""
        rows = self._all(
            "WITH root AS (SELECT r.* FROM messages m JOIN messages r ON r.id=COALESCE(m.thread_id,m.id)"
            " WHERE m.board_id=? AND m.id=? AND r.board_id=m.board_id AND r.thread_id IS NULL),"
            " page AS (SELECT * FROM messages WHERE board_id=? AND thread_id=(SELECT id FROM root)"
            f"{cutoff} ORDER BY id DESC LIMIT ?)"
            " SELECT r.*, (SELECT COUNT(*) FROM messages WHERE board_id=r.board_id AND thread_id=r.id) AS total"
            " FROM root r UNION ALL SELECT page.*, NULL AS total FROM page ORDER BY total DESC NULLS LAST, id",
            (board_id, message_id, board_id, *((before,) if before else ()), limit + 1))
        if not rows:
            raise BoardError(f"no message #{message_id} on this board")
        root, *replies = rows
        return {"root": _message(root), "replies": [_message(r) for r in replies[-limit:]],
                "total": root["total"], "more": len(replies) > limit}

    def thread_summaries(self, board_id: str, messages: list[Message]) -> dict[int, dict]:
        """Summarize only discussions represented by replies in this stream page."""
        known = {m.id: m for m in messages if m.board_id == board_id}
        roots = {m.thread_id for m in known.values() if m.thread_id is not None}
        stats = {}
        for batch in batched(roots, 500):
            marks = ",".join("?" * len(batch))
            rows = self._all("SELECT thread_id, COUNT(*) AS total, MAX(id) AS latest FROM messages"
                             f" WHERE board_id=? AND thread_id IN ({marks}) GROUP BY thread_id", (board_id, *batch))
            stats.update((r["thread_id"], r) for r in rows)
        missing = (set(stats) | {r["latest"] for r in stats.values()}) - known.keys()
        known.update((m.id, m) for m in self.messages_by_id(board_id, missing))
        return {mid: {"root": known[mid], "total": r["total"], "latest": known[r["latest"]]}
                for mid, r in stats.items() if mid in known and known[mid].thread_id is None}

    def max_message_id(self, board_id: str) -> int:
        return self._one("SELECT COALESCE(MAX(id), 0) AS n FROM messages WHERE board_id=?", (board_id,))["n"]

    def current_statuses(self, board_id: str) -> list[Message]:
        """Newest status per agent; older statuses are superseded."""
        rows = self._all(
            "SELECT * FROM messages WHERE id IN (SELECT MAX(id) FROM messages"
            " WHERE board_id=? AND kind='status' GROUP BY author) ORDER BY id",
            (board_id,),
        )
        return [_message(r) for r in rows]

    def open_items(self, board_id: str) -> list[Message]:
        """Questions and blockers nobody has replied to yet."""
        rows = self._all(
            "SELECT * FROM messages m WHERE board_id=? AND kind IN ('question','blocker','promise','approval')"
            f" AND {_PENDING} ORDER BY id",
            (board_id,),
        )
        return [_message(r) for r in rows]

    def recent_answers(self, board_id: str, limit: int = 12) -> list[Message]:
        """Include the user's direct replies even after another agent has read them."""
        rows = self._all("SELECT * FROM messages WHERE board_id=? AND"
                         " (kind IN ('answer','decision') OR (author=? AND kind='note'))"
                         " ORDER BY id DESC LIMIT ?", (board_id, USER, limit))
        return [_message(row) for row in reversed(rows)]

    def handoff_messages(self, board_id: str, reader: str) -> list[Message]:
        """Retain direct answers and approval scope when the agent resumes."""
        rows = self._all(
            "SELECT m.* FROM messages m JOIN messages q ON q.id=m.reply_to AND q.board_id=m.board_id"
            " WHERE m.board_id=? AND q.author=? AND m.delivery<>'fyi'"
            " AND ((m.kind='answer' AND q.kind IN ('question','blocker')) OR (m.kind='decision' AND q.kind='approval'))"
            " AND (m.target IS NULL OR (m.target=? AND m.delivery='action')) ORDER BY m.id DESC LIMIT 3",
            (board_id, reader, reader))
        return [_message(row) for row in rows]

    def request_statuses(self, board_id: str, ids: set[int]) -> dict:
        """Look up only requests in an inbox batch and those its answers refer to."""
        found = {}
        for batch in batched(ids, 500):
            q = ",".join("?" * len(batch))
            rows = self._all(
                f"SELECT m.id, m.kind, m.author, ({_PENDING}) AS pending FROM messages m"
                f" WHERE m.board_id=? AND m.id IN ({q}) AND m.kind IN ('question','blocker','approval')",
                (board_id, *batch))
            found.update((r["id"], r) for r in rows)
        return found

    def _upgrade_coordinators(self) -> None:
        """Import old approval grants once, without posting or waking anyone."""
        if not self._one("SELECT 1 FROM settings WHERE key LIKE ?", ("approvers:%",)):
            return
        with self.db.tx():
            # Consume the grants atomically. Old servers must not retain a second approval list.
            for row in self._all("DELETE FROM settings WHERE key LIKE ? RETURNING key, value", ("approvers:%",)):
                board_id = row["key"].split(":", 1)[1]
                for agent in json.loads(row["value"]):
                    # Zero means an existing appointment without a targeted announcement.
                    self.db.execute("UPDATE presence SET coordinator_notice=0 WHERE board_id=? AND agent=?"
                                    " AND state='active' AND coordinator_notice IS NULL AND agent<>?",
                                    (board_id, agent, USER))

    def coordinators(self, board_id: str) -> list[str]:
        rows = self._all("SELECT agent FROM presence WHERE board_id=? AND state='active'"
                         " AND coordinator_notice IS NOT NULL ORDER BY coordinator_notice, agent", (board_id,))
        return [r["agent"] for r in rows]

    def coordinator_author(self, board_id: str, by: str | GuestCoordinator) -> str | None:
        if isinstance(by, GuestCoordinator):
            return f"online[{by.nickname}]" if by.board_id == board_id else None
        return by if by in self.coordinators(board_id) else None

    def awaiting_approval(self, board_id: str) -> set[str]:
        return {r["author"] for r in self._all(f"SELECT DISTINCT author FROM messages WHERE board_id=? AND {_UNDECIDED}",
                                               (board_id,))}

    def withdraw_approval(self, board_id: str, approval_id: int, by: str) -> None:
        with self._edit_board(board_id):
            if self.db.execute(_WITHDRAW + " AND board_id=? AND id=? AND author=?",
                               (board_id, approval_id, by)).rowcount != 1:
                raise BoardError("only the requester can withdraw a pending approval")

    def withdraw_deleted_milestones(self, board_id, ids):
        """A pending batch can no longer apply if one of its targets or dependent links is gone."""
        pending = self._all(f"SELECT id, goal_deletion FROM messages WHERE board_id=? AND {_UNDECIDED}"
                            " AND goal_deletion IS NOT NULL", (board_id,))
        for row in pending:
            if any(int(mid) in ids for mid in json.loads(row["goal_deletion"])["versions"]):
                self.db.execute(_WITHDRAW + " AND id=?", (row["id"],))

    def request_goal_deletion(self, board_id: str, by: str, refs: list[int | str]) -> Message:
        """Bind a real approval to the exact goals. A free-text post can never schedule a deletion."""
        with self._edit_tasks(board_id) as tasks:
            if by not in self.coordinators(board_id):
                raise BoardError("only a coordinator can request goal deletion")
            plan = tasks.deletion_plan(refs)
            saved = json.dumps(plan, sort_keys=True)
            previous = self._one("SELECT * FROM messages WHERE board_id=? AND kind='approval' AND answered_by IS NULL"
                                 " AND goal_deletion=?", (board_id, saved))
            if previous:
                return _message(previous)
            refs = ["board goal" if ref == "board" else ref for ref in plan["goals"]]
            text = "Delete " + ", ".join(refs) + "? Approval deletes this set immediately."
            if plan["unlink"]:
                text += " Remove prerequisite links from " + ", ".join(f"m{i}" for i in plan["unlink"]) + "."
            msg = self.post_to(board_id, by, text, "approval")
            self.db.execute("UPDATE messages SET goal_deletion=? WHERE id=?", (saved, msg.id))
            msg.goal_deletion = saved
            return msg

    def decide(self, board_id: str, approval_id: int, approved: bool, note: str = "",
               by: str | GuestCoordinator = USER) -> Message:
        """Serialize a decision with revocation, departure and other decisions on this board."""
        with self._edit_board(board_id):
            return self._decide(board_id, approval_id, approved, note, by)

    def _decide(self, board_id, approval_id, approved, note, by):
        asked = self._one("SELECT * FROM messages WHERE id = ? AND board_id = ? AND kind = 'approval'",
                          (approval_id, board_id))
        if not asked:
            raise BoardError(f"#{approval_id} is not an approval request on this board")
        if by != USER:
            by = self.coordinator_author(board_id, by)
        if not by or by == asked["author"]:
            raise BoardError(f"only {self.user_name()} or a coordinator they named decides #{approval_id}, never their own")
        # one statement claims it, so deciders in two processes (viewer, coordinator's server) can't both post
        if self.db.execute("UPDATE messages SET answered_by = -1 WHERE id = ? AND answered_by IS NULL",
                           (approval_id,)).rowcount != 1:
            raise BoardError(f"#{approval_id} is already decided")
        if approved and asked["goal_deletion"]:
            if asked["author"] not in self.coordinators(board_id):
                raise BoardError("the requester no longer coordinates this board. deny this request")
            self._tasks(board_id).apply_deletion(json.loads(asked["goal_deletion"]), by)
        name = self.labels(board_id).get(asked["author"]) or asked["author"]
        text = (f"@{name} {'APPROVED' if approved else 'DENIED'} #{approval_id}"
                + ("" if by == USER else f" (coordinator for {self.user_name()})")
                + (f": {' '.join(note.split())[:800]}" if note.strip() else ""))  # capped: the post can't fail
        m = self.post_to(board_id, by, text, "decision", approval_id, delivery="action", target=asked["author"])
        self.db.execute("UPDATE messages SET answered_by=?, approved=?, goal_deletion=NULL WHERE id=?",
                        (m.id, int(approved), approval_id))
        return m

    def answer_open_questions(self, board_id: str, answer_id: int) -> int:
        """Explicit bulk resolution for callers supplying an answer. Pings never imply this action."""
        open_ids = [m.id for m in self.open_items(board_id) if m.kind == "question" and m.id < answer_id]
        for qid in open_ids:
            self.db.execute("UPDATE messages SET answered_by = ? WHERE id = ? AND board_id = ?", (answer_id, qid, board_id))
        return len(open_ids)

    def log_after(self, board_id: str, after_id: int) -> list[Message]:
        """Durable entries, answered questions/blockers and notes after a cutoff (statuses and open
        items are shown live from the whole board instead)."""
        rows = self._all(
            "SELECT * FROM messages m WHERE board_id=? AND id>? AND (kind IN ('decision','result','deadend','answer','note')"
            " OR (kind IN ('question','blocker','promise') AND (m.answered_by IS NOT NULL"
            " OR EXISTS (SELECT 1 FROM messages r WHERE r.reply_to = m.id)))"
            " OR (kind = 'approval' AND m.answered_by IS NOT NULL))"
            " ORDER BY id",
            (board_id, after_id),
        )
        return [_message(r) for r in rows]

    def snippets(self, ids: set[int], width: int = 70, *, author: str | None = None) -> dict[int, str]:
        """Short excerpts of replied-to messages, so a reply reads on its own."""
        if not ids:
            return {}
        q = ",".join("?" * len(ids))
        sql = f"SELECT id, content FROM messages WHERE id IN ({q})"
        rows = self._all(sql + " AND author=?", [*ids, author]) if author else self._all(sql, list(ids))
        return {r["id"]: (r["content"][:width] + "…" if len(r["content"]) > width else r["content"]) for r in rows}

    def read(self, key: str, since_id: int = 0, limit: int = 200) -> tuple[Board, list[Message]]:
        board = self.board_for_key(key)
        rows = self._all(
            "SELECT * FROM messages WHERE board_id=? AND id>? ORDER BY id LIMIT ?", (board.id, since_id, limit)
        )
        return board, [_message(r) for r in rows]

    def all_messages(self, board_id: str) -> list[Message]:
        return [_message(r) for r in self._all("SELECT * FROM messages WHERE board_id=? ORDER BY id", (board_id,))]

    def recent_messages(self, board_id: str, limit: int) -> tuple[list[Message], int]:
        self._upgrade_threads()
        rows = self._all("SELECT * FROM messages WHERE board_id=? ORDER BY id DESC LIMIT ?", (board_id, limit))
        total = len(rows) if len(rows) < limit else self._one(
            "SELECT COUNT(*) AS n FROM messages WHERE board_id=?", (board_id,))["n"]
        return [_message(r) for r in reversed(rows)], total

    def wait_for_messages(self, key: str, since_id: int, timeout: float, poll: float = 1.0) -> tuple[Board, list[Message]]:
        """Long-poll: return as soon as anything newer than since_id exists, or after timeout."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            board, msgs = self.read(key, since_id)
            if msgs or board.status != "open" or time.monotonic() >= deadline:
                return board, msgs
            time.sleep(poll)

    # ---- read cursors (shared by a session's MCP server and its hooks) ---

    def get_cursor(self, board_id: str, reader: str) -> int | None:
        row = self._one("SELECT last_id FROM cursors WHERE board_id=? AND reader=?", (board_id, reader))
        return row["last_id"] if row else None

    def start_cursor(self, board_id: str, reader: str, last_id: int) -> None:
        """A board preview can start a new reader. It must never acknowledge a returning reader's inbox."""
        self.db.execute("INSERT INTO cursors (board_id, reader, last_id) VALUES (?, ?, ?)"
                        " ON CONFLICT (board_id, reader) DO NOTHING", (board_id, reader, last_id))

    def set_cursor(self, board_id: str, reader: str, last_id: int, rewind: bool = False) -> None:
        """Advance a reader's cursor (never backwards unless rewind=True)."""
        update = "excluded.last_id" if rewind else \
            "CASE WHEN excluded.last_id > cursors.last_id THEN excluded.last_id ELSE cursors.last_id END"
        self.db.execute(
            "INSERT INTO cursors (board_id, reader, last_id) VALUES (?, ?, ?)"
            f" ON CONFLICT (board_id, reader) DO UPDATE SET last_id = {update}",
            (board_id, reader, last_id),
        )

    def record_wake_delivery(self, board_id: str, reader: str, message_ids) -> None:
        """A wake delivers individual posts without consuming the intervening inbox."""
        with self.db.tx():
            for mid in message_ids:
                self.db.execute(
                    "INSERT INTO wake_deliveries (board_id, reader, message_id) VALUES (?, ?, ?)"
                    " ON CONFLICT (board_id, reader, message_id) DO NOTHING",
                    (board_id, reader, mid),
                )

    def unread(self, board_id: str, reader: str, limit: int | None = 500, *,
               include_wake_deliveries: bool = False,
               active_only: bool = False, after_id: int = 0, wake_only: bool = False,
               after_time: float | None = None) -> list[Message]:
        """Others' messages after the cursor. Explicit rereads can include posts already queued as wakes."""
        sql = ("SELECT * FROM messages m WHERE m.board_id=? AND m.author<>?"
               " AND m.id>COALESCE((SELECT last_id FROM cursors WHERE board_id=? AND reader=?), 0)")
        params = [board_id, reader, board_id, reader]
        if after_id:
            sql += " AND m.id>?"
            params.append(after_id)
        if after_time is not None:
            sql += " AND m.created_at>?"
            params.append(after_time)
        if not include_wake_deliveries:
            sql += (" AND NOT EXISTS (SELECT 1 FROM wake_deliveries w"
                    " WHERE w.board_id=m.board_id AND w.reader=? AND w.message_id=m.id)")
            params.append(reader)
        if active_only or wake_only:
            sql += (" AND m.delivery != 'fyi' AND (m.target IS NULL OR (m.delivery='action' AND (m.target=?"
                    " OR (m.target=? AND EXISTS (SELECT 1 FROM coordinator_inbox i"
                    " JOIN presence p ON p.board_id=i.board_id AND p.agent=i.agent"
                    " WHERE i.board_id=m.board_id AND i.agent=? AND i.message_id=m.id"
                    " AND i.message_id>p.coordinator_notice AND p.state='active')))))")
            params.extend((reader, COORDINATORS, reader))
        if wake_only:
            # Discard passive traffic before loading message bodies on every idle poll. Bare
            # nickname prefixes use ':' or ',' and answers may have no addressee in their text.
            sql += (" AND (m.delivery='action' OR (m.delivery='auto' AND (m.kind='approval'"
                    " OR (m.kind='answer' AND EXISTS (SELECT 1 FROM messages q WHERE q.id=m.reply_to"
                    " AND q.author=? AND q.kind IN ('question','blocker')))"
                    " OR ((m.author=? OR m.kind IN ('note','question','blocker'))"
                    " AND (m.content LIKE ? OR m.content LIKE ? OR m.content LIKE ?)))))"
                    f" AND (m.kind NOT IN ('question','blocker','approval') OR ({_PENDING}))")
            params.extend((reader, USER, "%@%", "%:%", "%,%"))
        sql += " ORDER BY m.id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        messages = [_message(r) for r in self._all(sql, params)]
        if active_only or wake_only:
            for m in messages:
                if m.target == COORDINATORS:
                    m.target = reader
        return messages

    # ---- presence (who is around, and where they work) --------------------

    def touch(self, board_id: str, agent: str, cwd: str | None = None, toplevel: str | None = None,
              branch: str | None = None, level: int | None = None, *, tool: bool = False) -> None:
        """Record activity. The MCP server doesn't know the agent's working folder, so missing
        fields keep their last known value. Only MCP calls (level) and tool hooks start a turn."""
        self.db.execute(
            "INSERT INTO presence (board_id, agent, seen_at, state, cwd, toplevel, branch, level, working)"
            " VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?) ON CONFLICT (board_id, agent) DO UPDATE SET"
            " seen_at = excluded.seen_at, state = 'active',"
            " working = CASE WHEN excluded.working=1 THEN 1 ELSE presence.working END,"
            " cwd = COALESCE(excluded.cwd, presence.cwd),"
            " toplevel = COALESCE(excluded.toplevel, presence.toplevel),"
            " branch = COALESCE(excluded.branch, presence.branch),"
            " level = COALESCE(excluded.level, presence.level),"
            " coordinator_notice = CASE WHEN presence.state='active' THEN presence.coordinator_notice END",
            (board_id, agent, time.time(), cwd, toplevel, branch, level, int(tool or level is not None)),
        )
        if toplevel:
            # An MCP claim can precede the first hook that knows its checkout.
            self.db.execute(
                "UPDATE claims SET toplevel=? WHERE board_id=? AND agent=? AND toplevel=''"
                " AND NOT EXISTS (SELECT 1 FROM claims scoped WHERE scoped.board_id=claims.board_id"
                " AND scoped.path=claims.path AND scoped.toplevel=?)", (toplevel, board_id, agent, toplevel))

    def detach_hooks(self, board_id: str, agent: str) -> None:
        """A session can receive wakes on only one board. Keep its old assignments intact."""
        self.db.execute("UPDATE presence SET cwd=NULL, working=0 WHERE board_id=? AND agent=?", (board_id, agent))

    def set_working(self, board_id: str, agent: str, working: bool) -> None:
        """A Stop can change turn state without renewing presence or file locks."""
        self.db.execute("UPDATE presence SET working=? WHERE board_id=? AND agent=? AND state='active' AND working<>?",
                        (int(working), board_id, agent, int(working)))

    def mark_left(self, board_id: str, agent: str) -> bool:
        """Return whether the session just left, so repeated end signals need no new handoff."""
        with self._edit_board(board_id, require_open=False):
            return self._mark_left(board_id, agent) is not None

    def _mark_left(self, board_id: str, agent: str) -> list[int] | None:
        self.db.execute("DELETE FROM pairings WHERE board_id=? AND agent=?", (board_id, agent))
        self.db.execute(_WITHDRAW + " AND board_id=? AND author=?", (board_id, agent))
        self._retire_appointment(board_id, agent)
        departed = self._one(
            "INSERT INTO presence (board_id, agent, seen_at, state) VALUES (?, ?, ?, 'left')"
            " ON CONFLICT (board_id, agent) DO UPDATE SET state='left', seen_at=excluded.seen_at,"
            " working=0, coordinator_notice=NULL"
            " WHERE presence.state<>'left' RETURNING agent",
            (board_id, agent, time.time()),
        )
        if not departed:
            return None
        if not self._one("SELECT 1 FROM milestones WHERE board_id=? AND done_at IS NULL AND"
                         " ((owner=? AND vacated_owner IS NULL) OR (reviewer=? AND vacated_reviewer IS NULL)) LIMIT 1",
                         (board_id, agent, agent)):
            return []
        return self._tasks(board_id).vacate(agent)

    def end_session(self, board_id: str, agent: str, by: str = "user", reason: str | None = None,
                    announce: bool = True) -> Message | None:
        """The one way a session leaves a board, whoever notices it's over (the agent's SessionEnd hook,
        its parent session for a finished subagent, the user, the stale-session sweep): mark it left,
        free its files, unpin it, and tell the board. Unkept promises are always flagged; announce=False
        skips the plain "its files are free" note. If it's still alive, it reappears when it next acts."""
        with self._edit_board(board_id, require_open=False):
            board = self.get_board(board_id)
            name = self.labels(board_id).get(agent) or short_id(agent)
            work = self._mark_left(board_id, agent)
            self.release(board_id, agent, ["*"])
            self.set_waiting(board_id, agent, None)
            if board.status != "open" or work is None:
                return None
            items = [f"m{mid}" for mid in work[:10]]
            if goal := self._one("SELECT goal_notice FROM presence WHERE board_id=? AND agent=?"
                                 " AND goal_notice IS NOT NULL", (board_id, agent)):
                items.append(f"agent goal #{goal['goal_notice']}")
            if items:
                self.notify_goal_change(board_id, agent, f"{name} left. Check handoffs including {', '.join(items)}.")
        promises = [m for m in self.open_items(board_id) if m.kind == "promise" and m.author == agent]
        why = reason or f"was ended by the {by}"
        if promises:
            ids = ", ".join(f"#{m.id} ({_snip(m.content, 50)})" for m in promises[:3])
            return self.post_to(board, by, f"{name}'s session {why}. Unkept promise: {ids}. Pick it up or re-plan.",
                                "blocker")
        if not announce:
            return None
        return self.post_to(board, by, f"{name}'s session {why}; its files are free.", "note")

    def end_stale_sessions(self, older_than: float | None = None) -> list[tuple[str, str]]:
        """End sessions with no activity for SESSION_TIMEOUT (3 days by default) on open boards."""
        older_than = SESSION_TIMEOUT if older_than is None else older_than
        rows = self._all(
            "SELECT p.board_id, p.agent FROM presence p JOIN boards b ON b.id = p.board_id"
            " WHERE b.status='open' AND p.state='active' AND p.seen_at < ?",
            (time.time() - older_than,),
        )
        days = round(older_than / 86400, 1)
        for r in rows:
            self.end_session(r["board_id"], r["agent"], by="huddlehut",
                             reason=f"timed out after {days:g} days without activity")
        return [(r["board_id"], r["agent"]) for r in rows]

    def presence(self, board_id: str) -> dict[str, dict]:
        return {r["agent"]: dict(r) for r in self._all("SELECT * FROM presence WHERE board_id=?", (board_id,))}

    def live_agents(self, board_id: str, exclude: str | None = None) -> dict[str, dict]:
        """Agents active within IDLE_AFTER seconds that haven't left."""
        cutoff = time.time() - IDLE_AFTER
        return {a: p for a, p in self.presence(board_id).items()
                if p["state"] == "active" and p["seen_at"] >= cutoff and a != exclude}

    # ---- identity -----------------------------------------------------------
    # A client session (e.g. one Claude Code conversation) keeps one agent id for good, so a restarted or
    # resumed session is the same agent: same nickname, read position, files and promises.

    def identity(self, client: str, fresh: str) -> str:
        """The agent id this client session had before, or `fresh` (remembered from now on)."""
        self.db.execute("INSERT INTO identities (client, agent, created_at) VALUES (?, ?, ?)"
                        " ON CONFLICT (client) DO NOTHING", (client, fresh, time.time()))
        return self._one("SELECT agent FROM identities WHERE client=?", (client,))["agent"]

    def remember_identity(self, client: str, agent: str) -> bool:
        """Make `agent` this client session's identity, unless another session already is that agent: an
        identity belongs to one conversation (two Codex threads must never become one agent)."""
        if self.owner_of(agent) not in (None, client):
            return False
        self.db.execute("INSERT INTO identities (client, agent, created_at) VALUES (?, ?, ?)"
                        " ON CONFLICT (client) DO UPDATE SET agent = excluded.agent", (client, agent, time.time()))
        return True

    def take_identity(self, client: str, agent: str) -> None:
        """Hand a departed agent's identity to this client session: the session that held it left, so it
        gives it up (if that session ever comes back it starts as a new agent, not as this one)."""
        self.db.execute("DELETE FROM identities WHERE agent = ? AND client != ?", (agent, client))
        self.db.execute("INSERT INTO identities (client, agent, created_at) VALUES (?, ?, ?)"
                        " ON CONFLICT (client) DO UPDATE SET agent = excluded.agent", (client, agent, time.time()))

    def owner_of(self, agent: str) -> str | None:
        """The client session that is this agent, if one is on record."""
        row = self._one("SELECT client FROM identities WHERE agent = ? ORDER BY created_at DESC LIMIT 1", (agent,))
        return row["client"] if row else None

    def issue_ticket(self, board_id: str, agent: str) -> str:
        """A one-time ticket that lets whoever presents it on this board become this agent. The wake
        service hands one to an idle Codex agent with its wake message: if Codex resumes the thread with a
        fresh board server, join_board(ticket=...) gets the agent its identity back."""
        now = time.time()
        self.db.execute("DELETE FROM wake_tickets WHERE created_at < ?", (now - TICKET_TTL,))
        token = f"wk_{secrets.token_urlsafe(9)}"
        self.db.execute("INSERT INTO wake_tickets (token, board_id, agent, created_at) VALUES (?, ?, ?, ?)",
                        (token, board_id, agent, now))
        return token

    def redeem_ticket(self, token: str, board_id: str) -> str | None:
        """The agent a ticket stands for, if it's for this board and still fresh. Each ticket works once."""
        row = self._one("SELECT agent FROM wake_tickets WHERE token = ? AND board_id = ? AND created_at >= ?",
                        (token, board_id, time.time() - TICKET_TTL))
        self.db.execute("DELETE FROM wake_tickets WHERE token = ?", (token,))
        return row["agent"] if row else None

    def has_appointment(self, agent: str) -> bool:
        return bool(self._one("SELECT 1 FROM presence WHERE agent=?"
                              " AND (coordinator_notice IS NOT NULL OR goal_notice IS NOT NULL)", (agent,)))

    def dormant_holder(self, board_id: str, nickname: str, tool: str, client: str | None = None) -> str | None:
        """The agent of the same tool that held this nickname here and has since left or gone idle: the
        same agent coming back. One that left is free for any session asking for its name (a resumed
        Codex agent comes back on a new thread). One that is only idle stays with its own session, which
        may still wake; an active holder is someone else."""
        cutoff = time.time() - IDLE_AFTER
        for agent, p in self.presence(board_id).items():
            if p.get("nickname") != nickname.strip().lower() or tool_of(agent) != tool:
                continue
            # Taking a nickname transfers the identity globally, including appointments on other boards.
            if self.has_appointment(agent):
                return None
            if p["state"] == "left" or (p["seen_at"] < cutoff and self.owner_of(agent) in (None, client)):
                return agent
        return None

    # ---- nicknames ----------------------------------------------------------
    # Agents pick a cute one-word name when they join. The id (claude-code-3f2a) stays the key
    # for cursors, claims and hooks; the nickname is what everyone reads and @mentions.

    def nicknames(self, board_id: str) -> dict[str, str]:
        return {r["agent"]: r["nickname"] for r in self._all(
            "SELECT agent, nickname FROM presence WHERE board_id=? AND nickname IS NOT NULL", (board_id,))}

    def set_nickname(self, board_id: str, agent: str, wanted: str | None = None) -> tuple[str, str | None]:
        """Give an agent a nickname on a board. Returns (nickname, why the wanted one wasn't used)."""
        current = self.nicknames(board_id)
        taken = {n for a, n in current.items() if a != agent} | {self.user_name()}
        why = None
        nick = re.sub(r"[^a-z0-9-]", "", (wanted or "").strip().lower().replace(" ", "-"))[:16].strip("-")
        if wanted is not None and wanted.strip():
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,15}", nick) or nick in RESERVED_NICKNAMES:
                why, nick = f"'{wanted.strip()}' isn't usable (one short word, letters first)", ""
            elif nick in taken:
                why, nick = f"'{nick}' is taken", ""
        if not nick:
            nick = current.get(agent) if current.get(agent) and current[agent] not in taken else ""
        if not nick:
            nick = default_nickname(agent, taken)
        self.touch(board_id, agent)
        self.db.execute("UPDATE presence SET nickname=? WHERE board_id=? AND agent=?", (nick, board_id, agent))
        return nick, why

    def _session_question(self, board_id: str, agent: str, ask: str) -> str:
        """A Stop can repeat an approval, even after the decision has arrived. Pin only separate questions."""
        if "\n" in ask:
            return ask  # keep a structured choice question intact

        def references(text):
            return {int(n) for n in re.findall(r"#([1-9]\d{0,17})\b", text)}

        own = {m.id for m in self.messages_by_id(board_id, references(ask))
               if m.author == agent and m.kind == "approval"}
        if own:
            # A new question about the scope of an old approval still needs an answer.
            def echo(sentence):
                return ("?" not in sentence and references(sentence) & own
                        and re.search(r"\b(?:waiting|awaiting|need)\b.*\b(?:approval|permission|go-ahead)\b", sentence, re.I))
            return " ".join(s for s in re.split(r"(?<=[.!?])\s+", ask) if not echo(s))
        # An exact copy may arrive after a fast decision, before the requester reads it.
        rows = self._all("SELECT content FROM messages WHERE board_id=? AND author=? AND kind='approval'"
                         " AND (answered_by IS NULL OR answered_by > COALESCE("
                         " (SELECT last_id FROM cursors WHERE board_id=? AND reader=?), 0))",
                         (board_id, agent, board_id, agent))
        if rows and re.fullmatch(r"(?:still )?(?:waiting (?:on|for)|awaiting) your (?:approval|go-ahead)[.!]?", ask, re.I):
            return ""
        return "" if any(ask == ask_tail(r["content"]) for r in rows) else ask

    def set_waiting(self, board_id: str, agent: str, question: str | None, *, waiting_at: float | None = None) -> bool:
        """Record that an agent's session is waiting on the user (its last reply, trimmed), or clear it."""
        question = question and self._session_question(board_id, agent, ask_tail(question))
        if question:
            # A late Stop must not rejoin a session that already left.
            now = time.time()
            self.db.execute("INSERT INTO presence (board_id, agent, seen_at, waiting, waiting_at) VALUES (?, ?, ?, ?, ?)"
                            " ON CONFLICT (board_id, agent) DO UPDATE SET seen_at=excluded.seen_at,"
                            " waiting=excluded.waiting, waiting_at=excluded.waiting_at WHERE presence.state='active'",
                            (board_id, agent, now, question, now))
        else:
            sql = "UPDATE presence SET waiting=NULL, waiting_at=NULL WHERE board_id=? AND agent=? AND waiting IS NOT NULL"
            if waiting_at is None:
                self.db.execute(sql, (board_id, agent))
            elif self.db.execute(sql + " AND waiting_at=?", (board_id, agent, waiting_at)).rowcount != 1:
                raise BoardError("this question changed or was already answered")
        return bool(question)

    def set_model(self, board_id: str, agent: str, model: str) -> None:
        model = re.sub(r"[^\w.\-/: ]", "", model.strip())[:48]
        if model:
            self.touch(board_id, agent)
            self.db.execute("UPDATE presence SET model=? WHERE board_id=? AND agent=?", (model, board_id, agent))

    def labels(self, board_id: str) -> dict[str, str]:
        """Display name per agent: its nickname, else its 4-char tag. The user shows by their name."""
        presence = self.presence(board_id)
        claims = self.claims(board_id)
        authors = {r["author"] for r in self._all("SELECT DISTINCT author FROM messages WHERE board_id=?", (board_id,))}
        everyone = set(presence) | authors | {c["agent"] for c in claims}
        names = {a: presence.get(a, {}).get("nickname") or short_id(a) for a in everyone}
        if USER in names:
            names[USER] = self.user_name()
        return names

    # ---- the user's name ----------------------------------------------------
    # The human's posts are always authored "user" (that's what @user, pins and agents key on); this is
    # the name everyone sees for it. On a shared database everyone's viewer posts as "user" and shares it.

    def user_name(self) -> str:
        row = self._one("SELECT value FROM settings WHERE key='user_name'")
        return row["value"] if row else USER

    def set_user_name(self, wanted: str) -> str:
        name = re.sub(r"[^a-z0-9-]", "", wanted.strip().lower().replace(" ", "-"))[:16].strip("-")
        if not name or name == USER:
            self.db.execute("DELETE FROM settings WHERE key='user_name'")
            return USER
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,15}", name) or name in RESERVED_NICKNAMES:
            raise BoardError(f"'{wanted.strip()}' isn't usable: one short word, letters first")
        clash = self._one("SELECT b.name FROM presence p JOIN boards b ON b.id = p.board_id"
                          " WHERE b.status='open' AND p.nickname=? AND p.state != 'left' LIMIT 1", (name,))
        if clash:
            raise BoardError(f"an agent on {clash['name']} is called {name}; pick another name")
        self.db.execute("INSERT INTO settings (key, value) VALUES ('user_name', ?)"
                        " ON CONFLICT (key) DO UPDATE SET value = excluded.value", (name,))
        return name

    # ---- file inventory (who is working on which files) --------------------

    def claims(self, board_id: str) -> list[dict]:
        rows = self._all("SELECT * FROM claims WHERE board_id=? ORDER BY agent, path", (board_id,))
        cutoff = time.time() - IDLE_AFTER
        return [dict(r, locked=r["locked"] if r["since"] >= cutoff else 0) for r in rows]

    def _overlaps(self, board_id, agent, paths, toplevel):
        """Partition live conflicts from the caller's own claims and expired overlaps."""
        from .claims import overlap

        live = self.live_agents(board_id, exclude=agent)
        cutoff = time.time() - IDLE_AFTER
        held, other = [], []
        for c in self.claims(board_id):
            if toplevel and c["toplevel"] and c["toplevel"] != toplevel:
                continue
            group = held if c["agent"] in live and c["since"] >= cutoff else other
            group.extend((p, c) for p in paths if overlap(p, c["path"]))
        return held, other

    def conflicts(self, board_id: str, agent: str, paths, toplevel: str | None = None) -> list[tuple[str, dict]]:
        """Active overlaps in this checkout. A claim without a known checkout counts everywhere."""
        return self._overlaps(board_id, agent, paths, toplevel)[0]

    def claim(self, board_id: str, agent: str, paths, toplevel: str | None = None,
              lock: bool = False) -> list[tuple[str, dict]]:
        """Claim paths (files or globs) in a checkout. Paths another active agent holds there are not
        taken; those are returned as conflicts. Claims of idle or departed agents are taken over.
        lock=True blocks edits until release, unlock or inactivity on the covered paths."""
        with self._edit_board(board_id):
            conflicts, other = self._overlaps(board_id, agent, paths, toplevel)
            free = set(paths) - {p for p, _ in conflicts}
            now = time.time()
            # An exact-path upsert cannot retire an overlapping glob. Renew live locks only.
            overlaps = {(c["toplevel"], c["path"]): c for p, c in other if p in free}
            for (top, path), c in overlaps.items():
                if c["agent"] != agent:
                    self.db.execute("DELETE FROM claims WHERE board_id=? AND toplevel=? AND path=?",
                                    (board_id, top, path))
                elif c["locked"] and top == (toplevel or "") and path not in free:
                    self.db.execute("UPDATE claims SET since=? WHERE board_id=? AND toplevel=? AND path=?",
                                    (now, board_id, top, path))
            for p in free:
                self.db.execute(
                    "INSERT INTO claims (board_id, toplevel, path, agent, since, locked) VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (board_id, toplevel, path) DO UPDATE SET"
                    " locked = CASE WHEN excluded.locked = 1 THEN 1"
                    " WHEN claims.since >= ? THEN claims.locked ELSE 0 END,"
                    " agent = excluded.agent, since = excluded.since",
                    (board_id, toplevel or "", p, agent, now, int(lock), now - IDLE_AFTER),
                )
            return conflicts

    def _release(self, board_id, agent, paths, toplevel, *, unlock):
        sql = ("UPDATE claims SET locked=0" if unlock else "DELETE FROM claims") + " WHERE board_id=? AND agent=?"
        args = [board_id, agent]
        if "*" not in paths:
            if not paths:
                return 0
            sql += " AND toplevel=? AND path IN (" + ",".join("?" * len(paths)) + ")"
            args.extend([toplevel or "", *paths])
        return self.db.execute(sql, args).rowcount

    def unlock(self, board_id: str, agent: str, paths=("*",), toplevel: str | None = None) -> int:
        """Keep claims but drop locks in this checkout. "*" applies across checkouts."""
        return self._release(board_id, agent, paths, toplevel, unlock=True)

    def release(self, board_id: str, agent: str, paths=("*",), toplevel: str | None = None) -> int:
        """Release named claims in this checkout. "*" releases all of this agent's claims."""
        return self._release(board_id, agent, paths, toplevel, unlock=False)

    # ---- collective goal ---------------------------------------------------
    # The board's goal plus a checklist of milestones everyone works toward. The user sets them in the
    # viewer; agents check milestones off with the goal tool.

    def _tasks(self, board_id: str):
        from .tasks import Tasks

        return Tasks(self, board_id)

    @contextmanager
    def _edit_board(self, board_id: str, *, require_open: bool = True):
        # Serialize assignments, departures and dependency changes. SQLite already uses BEGIN IMMEDIATE.
        with self.db.tx():
            lock = " FOR UPDATE" if self.db.kind == "postgres" else ""
            row = self._one("SELECT status FROM boards WHERE id=?" + lock, (board_id,))
            if not row:
                raise BoardError(f"no board {board_id}")
            if require_open and row["status"] != "open":
                raise BoardError(f"board {board_id} is closed; it is read-only")
            yield

    @contextmanager
    def _edit_tasks(self, board_id: str):
        with self._edit_board(board_id):
            yield self._tasks(board_id)

    def _upgrade_approvals(self):
        """Reconcile approvals left behind by older servers and Stop hooks."""
        orphan = (" AND EXISTS (SELECT 1 FROM presence p WHERE p.board_id=messages.board_id"
                  " AND p.agent=messages.author AND p.state='left')")
        if self._one(f"SELECT 1 FROM messages WHERE {_UNDECIDED}" + orphan + " LIMIT 1"):
            self.db.execute(_WITHDRAW + orphan)
        # Only reconcile chat pins once. Each tool hook opens a fresh Store.
        if self._one("SELECT 1 FROM settings WHERE key='approval_pins_migrated'"):
            return
        for p in self._all("SELECT board_id, agent, waiting, waiting_at FROM presence"
                           " WHERE state='active' AND waiting IS NOT NULL"):
            ask = self._session_question(p["board_id"], p["agent"], p["waiting"])
            if ask != p["waiting"]:
                self.db.execute("UPDATE presence SET waiting=?, waiting_at=? WHERE board_id=? AND agent=? AND waiting_at=?",
                                (ask or None, p["waiting_at"] if ask else None, p["board_id"], p["agent"], p["waiting_at"]))
        self.db.execute("INSERT INTO settings (key, value) VALUES ('approval_pins_migrated', '1') ON CONFLICT DO NOTHING")

    def _upgrade_vacancies(self):
        """Release assignments left behind by older servers, including their stale action notices."""
        rows = self._all("SELECT DISTINCT m.board_id FROM milestones m JOIN presence p ON m.board_id=p.board_id"
                         " WHERE m.done_at IS NULL AND p.state='left' AND ((m.owner=p.agent AND m.vacated_owner IS NULL)"
                         " OR (m.reviewer=p.agent AND m.vacated_reviewer IS NULL))")
        for row in rows:
            with self._edit_board(row["board_id"], require_open=False):
                self._tasks(row["board_id"]).vacate()

    def notify_goal_change(self, board_id, by, detail=None, *, notified=()):
        """One outstanding task-list wake per coordinator. Handoffs and agent goals carry their own details."""
        sql = ("SELECT p.agent, p.nickname FROM presence p WHERE p.board_id=? AND p.state='active'"
               " AND p.coordinator_notice IS NOT NULL AND p.agent<>?")
        if not detail:
            sql += (" AND NOT EXISTS (SELECT 1 FROM coordinator_inbox i"
                    " LEFT JOIN wake_deliveries w ON w.board_id=i.board_id AND w.reader=i.agent AND w.message_id=i.message_id"
                    " WHERE i.board_id=p.board_id AND i.agent=p.agent AND i.reminder=1 AND i.message_id>p.coordinator_notice"
                    " AND i.message_id>COALESCE((SELECT last_id FROM cursors WHERE board_id=p.board_id"
                    " AND reader=p.agent),0) AND w.message_id IS NULL)")
        leads = {r["agent"]: r["nickname"] or short_id(r["agent"])
                 for r in self._all(sql + " ORDER BY p.coordinator_notice, p.agent", (board_id, by))
                 if r["agent"] not in notified}
        if not leads:
            return
        text = detail or "Goals changed. Check task() for current assignments."
        names = ", ".join("@" + name for name in leads.values())
        if len(names) + 1 + len(text) > MAX_POST_CHARS:
            names = COORDINATORS
        msg = self.post_to(board_id, "huddlehut", f"{names} {text}", delivery="action", target=COORDINATORS)
        for lead in leads:
            self.db.execute("INSERT INTO coordinator_inbox (board_id, agent, message_id, reminder) VALUES (?, ?, ?, ?)",
                            (board_id, lead, msg.id, int(not detail)))

    def _retire_appointment(self, board_id, agent) -> None:
        row = self._one("SELECT coordinator_notice FROM presence WHERE board_id=? AND agent=?", (board_id, agent))
        if not row or row["coordinator_notice"] is None:
            return
        notice = row["coordinator_notice"]
        # These requests belong to this appointment, even if the agent rejoins with the same ID.
        self.db.execute(_WITHDRAW + " AND board_id=? AND author=? AND goal_deletion IS NOT NULL", (board_id, agent))
        self.db.execute("DELETE FROM coordinator_inbox WHERE board_id=? AND agent=?", (board_id, agent))
        self.db.execute("UPDATE messages SET delivery='update' WHERE board_id=? AND target=? AND delivery='action'"
                        " AND (id=? OR (author='huddlehut' AND reply_to=?))", (board_id, agent, notice, notice))
        self.db.execute("UPDATE presence SET coordinator_notice=NULL WHERE board_id=? AND agent=?", (board_id, agent))

    def set_coordinators(self, board_id: str, agents: list[str] | None = None, *,
                         agent=None, enabled=None, previous=None) -> None:
        """Replace the list, or toggle one member without overwriting hidden members in the graph."""
        with self._edit_board(board_id):
            current = self.coordinators(board_id)
            if previous is not None and previous != current:
                raise BoardError("Coordinators changed. Cancel and reopen the list.")
            if agents is None and isinstance(agent, str) and isinstance(enabled, bool):
                agents = current + [agent] if enabled else [a for a in current if a != agent]
            elif agent is not None or enabled is not None:
                raise BoardError("choose a list or one member")
            if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
                raise BoardError("expected a list of board member IDs")
            agents = list(dict.fromkeys(agents))
            members = self.presence(board_id)
            if any(a == USER or members.get(a, {}).get("state") != "active" for a in agents):
                raise BoardError("choose a current board member as coordinator")
            if set(current) == set(agents):
                return
            labels = self.labels(board_id)
            for old in set(current) - set(agents):
                self._retire_appointment(board_id, old)
                self.post_to(board_id, USER, f"@{labels[old]} no longer coordinates.", "decision", delivery="update")
            for new in agents:
                if new in current:
                    continue
                msg = self.post_to(board_id, USER, f"@{labels[new]} coordinates. Check task() for assignments and "
                                   "handoffs. Decide only other agents' requests.", "decision", delivery="action", target=new)
                self.db.execute("UPDATE presence SET coordinator_notice=? WHERE board_id=? AND agent=?",
                                (msg.id, board_id, new))

    def _finish_agent_goal(self, board_id: str, by: str, agent: str, goal_id: int, *,
                           complete: bool = False, notify: bool = True) -> dict:
        """Retire one exact assignment inside the caller's _edit_board transaction."""
        if complete:
            if agent != by:
                raise BoardError("only the recipient can complete their own goal")
        elif by != USER:
            by = self.coordinator_author(board_id, by)
            if not by:
                raise BoardError("only a designated coordinator can withdraw agent goals")
        if type(goal_id) is not int or not 0 < goal_id < 2**63 or agent == USER:
            raise BoardError("expected a member and an agent goal ID")
        member = self._one("UPDATE presence SET objective=NULL, goal_notice=NULL, goal_read_at=NULL"
                           " WHERE board_id=? AND agent=? AND goal_notice=? RETURNING state",
                           (board_id, agent, goal_id))
        if not member:
            raise BoardError("stale goal ID. Check the current agent goal")
        self.db.execute("UPDATE messages SET delivery='update' WHERE id=?", (goal_id,))
        if complete:
            self.post_to(board_id, by, f"Completed agent goal #{goal_id}.", "result", delivery="update")
        elif member["state"] == "active":
            self.post_to(board_id, by, f"Withdrew agent goal #{goal_id}. Check for new instructions.",
                         "decision", delivery="action", target=agent)
        if notify:
            action = "completed" if complete else "withdrawn"
            self.notify_goal_change(board_id, by, f"Agent goal #{goal_id} {action}.", notified=(agent,))
        return {"agent": agent, "goal_notice": None}

    def agent_goal(self, board_id: str, by: str | GuestCoordinator, agent: str, objective: str | None,
                   goal_id: int | None, *, complete: bool = False) -> dict:
        """One open objective per member. The targeted notice is its stable version."""
        with self._edit_board(board_id):
            if by == USER:
                if objective != "" or complete:
                    raise BoardError("the viewer can only withdraw agent goals")
                return self._finish_agent_goal(board_id, by, agent, goal_id)
            who = agent.strip().removeprefix("@")
            members = self.presence(board_id)
            matches = [by] if who == "me" else [a for a, p in members.items()
                                                if a == who or p["nickname"] == who.lower()]
            if len(matches) != 1 or matches[0] not in members or matches[0] == USER:
                raise BoardError("choose one unambiguous member of this board")
            member = members[matches[0]]
            target, current = member["agent"], member["goal_notice"]
            if complete or objective == "":
                if complete and objective is not None:
                    raise BoardError("complete a goal separately from assigning one")
                return self._finish_agent_goal(board_id, by, target, goal_id, complete=complete)
            if objective is None:
                if goal_id is not None:
                    raise BoardError("include an empty objective to withdraw an agent goal")
                if by == target and current and not member["goal_read_at"]:
                    self.db.execute("UPDATE presence SET goal_read_at=? WHERE board_id=? AND agent=?",
                                    (time.time(), board_id, target))
                return member
            by = self.coordinator_author(board_id, by)
            if not by:
                raise BoardError("only a designated coordinator can assign agent goals")
            if current or goal_id is not None:
                raise BoardError("an existing goal must be completed or withdrawn by ID before assigning another")
            if member["state"] != "active" or target == by:
                raise BoardError("choose another current agent")
            if not objective.strip() or len(objective) > MAX_POST_CHARS:
                raise BoardError(f"use a nonempty objective up to {MAX_POST_CHARS} characters")
            name = member["nickname"] or short_id(target)
            notice = self.post_to(board_id, by, f'@{name} new agent goal. Call goal(agent="me").',
                                  "decision", delivery="action", target=target)
            self.db.execute("UPDATE presence SET objective=?, goal_notice=? WHERE board_id=? AND agent=?",
                            (objective.strip(), notice.id, board_id, target))
            self.notify_goal_change(board_id, by, f'Agent goal #{notice.id} assigned. Check goal(agent="{name}").',
                                    notified=(target,))
            return {"agent": target, "objective": objective.strip(), "goal_notice": notice.id}

    def milestones(self, board_id: str) -> list[dict]:
        return list(self._tasks(board_id).items.values())

    def _milestone(self, board_id: str, mid: int) -> dict:
        return self._tasks(board_id).get(mid)

    def milestone_history(self, board_id: str, mid: int) -> list[dict]:
        if not self._one("SELECT id FROM milestones WHERE board_id=? AND id=?", (board_id, mid)):
            raise BoardError(f"no milestone {mid} on this board")
        return self.milestone_histories(board_id, mid).get(mid, [])

    def milestone_histories(self, board_id: str, mid: int | None = None) -> dict[int, list[dict]]:
        clause = " AND r.milestone_id=?" if mid is not None else ""
        rows = self._all("SELECT r.* FROM milestone_reviews r JOIN milestones m ON m.id=r.milestone_id"
                         f" WHERE m.board_id=?{clause} ORDER BY r.milestone_id, r.revision",
                         (board_id, mid) if mid is not None else (board_id,))
        histories = {}
        for row in rows:
            review = dict(row)
            if review["approved"] is not None:
                review["approved"] = bool(review["approved"])
            histories.setdefault(review["milestone_id"], []).append(review)
        return histories

    def add_milestone(self, board_id: str, text: str, by: str, *, owner: str | None = None,
                      reviewer: str | None = None, depends_on: list[int] | None = None) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.add(text, by, owner, reviewer, depends_on)

    def configure_milestone(self, board_id: str, mid: int, by: str | GuestCoordinator, *, owner: str | None = None,
                            reviewer: str | None = None, depends_on: list[int] | None = None) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.configure(mid, by, owner, reviewer, depends_on)

    def set_milestone_progress(self, board_id: str, mid: int, by: str, active: bool) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.set_progress(mid, by, active)

    def submit_milestone(self, board_id: str, mid: int, by: str, evidence: str, revision: int | None = None) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.submit(mid, by, evidence, revision)

    def review_milestone(self, board_id: str, mid: int, by: str, approve: bool, feedback: str, revision: int) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.review(mid, by, approve, feedback, revision)

    def set_milestone_done(self, board_id: str, mid: int, by: str, done: bool = True) -> dict:
        with self._edit_tasks(board_id) as tasks:
            return tasks.set_done(mid, by, done)

    def delete_milestone(self, board_id: str, mid: int, *, unlink: list[int] | None = None) -> None:
        with self._edit_tasks(board_id) as tasks:
            tasks.delete({mid}, [] if unlink is None else unlink)

    def set_goal(self, board_id: str, goal: str, *, by: str | None = None) -> Board:
        goal = " ".join(goal.split())[:MAX_POST_CHARS]
        self.db.execute("UPDATE boards SET goal=? WHERE id=?", (goal, board_id))
        if by:
            # Coordinating a goal change is directed work even without a personal assignment.
            names = self.nicknames(board_id)
            leads = ["@" + (names.get(a) or short_id(a)) for a in self.coordinators(board_id) if a != by]
            audience = " ".join(["@all", *leads])
            text = f"new goal: {goal}" if goal else "goal cleared"
            self.post_to(board_id, by, f"{audience} {text}"[:MAX_POST_CHARS], kind="decision", delivery="action")
        return self.get_board(board_id)

    # ---- viewer -------------------------------------------------------------

    def board_stats(self, active_since: float | None = None) -> dict[str, dict]:
        """Aggregate messages and presence separately so each board's counts stay independent."""
        if active_since is None:
            active_since = time.time() - IDLE_AFTER
        rows = self._all(
            "SELECT b.id, b.name, b.project, b.goal, b.status, b.created_at, b.closed_at,"
            " COALESCE(m.messages, 0) AS messages, COALESCE(m.last_at, b.created_at) AS last_at,"
            " COALESCE(p.agents, 0) AS agents, COALESCE(p.active_agents, 0) AS active_agents FROM boards b"
            " LEFT JOIN (SELECT board_id, COUNT(*) AS messages, MAX(created_at) AS last_at"
            " FROM messages GROUP BY board_id) m ON m.board_id=b.id"
            " LEFT JOIN (SELECT board_id, COUNT(*) AS agents,"
            " COUNT(*) FILTER (WHERE state='active' AND seen_at>=?) AS active_agents"
            " FROM presence GROUP BY board_id) p ON p.board_id=b.id ORDER BY b.created_at DESC", (active_since,))
        return {r["id"]: dict(r) for r in rows}

    def list_memories(self, project: str | None = None, board_id: str | None = None, limit: int = 200) -> list[dict]:
        sql, args = "SELECT * FROM memories WHERE 1=1", []
        if project:
            sql += " AND project = ?"
            args.append(project)
        if board_id:
            sql += " AND board_id = ?"
            args.append(board_id)
        rows = self._all(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", [*args, limit])
        return [{"id": r["id"], "title": r["title"], "technique": r["technique"], "when_to_apply": r["when_to_apply"],
                 "tags": r["tags"].split(), "project": r["project"], "from_board": r["board_id"]} for r in rows]

    # ---- memories ---------------------------------------------------------

    def add_memories(self, board_id: str, project: str, lessons: list[dict]) -> int:
        now = time.time()
        with self.db.tx():
            self.db.execute("DELETE FROM memories WHERE board_id=?", (board_id,))  # idempotent re-distill
            for l in lessons:
                self.db.execute(
                    "INSERT INTO memories (board_id, project, title, technique, when_to_apply, tags, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (board_id, project, l["title"], l["technique"], l["when_to_apply"], " ".join(l.get("tags", [])), now),
                )
        return len(lessons)

    def search_memories(self, query: str, project: str | None = None, limit: int = 8) -> list[dict]:
        """Full-text retrieval over distilled lessons (BM25 on SQLite, ts_rank on Postgres).
        Words are OR'ed so partial matches still rank."""
        terms = [t for t in "".join(c if c.isalnum() else " " for c in query).split() if t]
        if not terms:
            return []
        args: list = []
        if self.db.kind == "postgres":
            sql = (
                "SELECT m.*, ts_rank(m.search, q) AS score FROM memories m, to_tsquery('english', ?) q"
                " WHERE m.search @@ q"
            )
            args.append(" | ".join(terms))
            order = "score DESC"
        else:
            sql = (
                "SELECT m.*, bm25(memories_fts, 4.0, 2.0, 2.0, 3.0, 1.0) AS score FROM memories_fts"
                " JOIN memories m ON m.id = memories_fts.rowid WHERE memories_fts MATCH ?"
            )
            args.append(" OR ".join(f'"{t}"' for t in terms))
            order = "score"
        if project:
            sql += " AND m.project = ?"
            args.append(project)
        sql += f" ORDER BY {order} LIMIT ?"
        args.append(limit)
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "technique": r["technique"],
                "when_to_apply": r["when_to_apply"],
                "tags": r["tags"].split(),
                "project": r["project"],
                "from_board": r["board_id"],
            }
            for r in self._all(sql, args)
        ]
