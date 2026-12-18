"""What a joining agent reads, built mostly without a model.

Message kinds have lifecycles (see store.MESSAGE_KINDS), so the board summarizes itself:
  Now    newest `status` per agent (older statuses are superseded)
  Open   questions/blockers nobody has replied to
  Log    decisions, results, dead ends, answers; only the newest few notes
Agents get a role-specific handoff on busy boards. The CLI can additionally fold older
entries into a shared background summary using a model.
"""

from __future__ import annotations

import os
from pathlib import Path

import time

from .store import IDLE_AFTER, USER, Board, Message, Pairing, Store, env, fmt_message, short_id, short_model

MODEL = os.environ.get("HUDDLEHUT_COMPACT_MODEL", os.environ.get("HUDDLEHUT_MODEL", "claude-opus-5-5"))
COMPACT_AFTER_CHARS = int(os.environ.get("HUDDLEHUT_COMPACT_AFTER_CHARS", "6000"))  # ~1.5K tokens
KEEP_RAW = 6        # newest log entries always shown verbatim
NOTES_SHOWN = 3     # older notes are chatter: hidden from the view (still folded into summaries)
MAX_LOG = 20        # verbatim cap if summarizing fails
HANDOFF_CHARS = 4800  # target for agent joins, including open requests and decisions
JOIN_TIMEOUT = 40   # seconds; stays under Codex's default 60s tool timeout

SYSTEM = """You compress the older part of a coordination log shared by AI agents in separate \
sessions on one project. Their current statuses and open questions are shown separately; cover only \
background a newcomer needs: decisions + why, done, dead ends (so nobody retries), resolved questions, \
constraints.

Merge new entries into previous summary. Keep what's still true, drop superseded. Caveman style: \
fragments under short headings, no articles or filler, no made-up abbreviations. Keep paths, \
commands, errors, numbers, negations. Attribute decisions to agents. Under 150 words. Output only \
the summary."""


def render_entries(store: Store, msgs: list[Message], shown_ids: set[int] | None = None) -> str:
    """Lines for messages; a reply to something not shown alongside it gets a snippet of the target."""
    return "\n".join(entry_lines(store, msgs, shown_ids))


def entry_lines(store: Store, msgs: list[Message], shown_ids: set[int] | None = None, *,
                reply_context: bool = True) -> list[str]:
    if not msgs:
        return []
    shown_ids = shown_ids or {m.id for m in msgs}
    targets = {m.reply_to for m in msgs if m.reply_to and m.reply_to not in shown_ids}
    snips = store.snippets(targets) if reply_context else {}
    # Rendering a page only needs nicknames. Looking up all board labels scans the entire message log.
    names = store.nicknames(msgs[0].board_id)
    if any(m.author == USER for m in msgs):
        user = store.user_name()
        names[USER] = user if user == USER else f"{user} (user)"
    return [fmt_message(m, snips.get(m.reply_to, ""), names.get(m.author) or short_id(m.author)) for m in msgs]


def render_inbox(store: Store, reader: str, msgs: list[Message], *, flag: bool = True, full: bool = False) -> str:
    """Same delivery policy for post results, reads and automatic hooks. Keep evidence intact in storage."""
    from dataclasses import replace
    from .mentions import needs, preview_ids

    if not msgs:
        return ""
    actions = {m.id for m in needs(store, msgs[0].board_id, reader, msgs)} if flag else set()
    previews = set() if full else preview_ids(store, reader, msgs) - actions
    shown = [replace(m, content="[preview] " + " ".join(m.content.split())[:80] + "…")
             if m.id in previews else m for m in msgs]
    lines = [("@you " if m.id in actions else "") + entry for m, entry in zip(shown, entry_lines(store, shown))]
    if previews:
        lines.append(f"Full posts: read_messages(ids=[{min(previews)}]) or pass several IDs.")
    return "\n".join(lines)


def take_inbox(store: Store, board_id: str, reader: str, limit: int, chars: int) -> tuple[list[Message], bool]:
    """Deliver complete posts. If the next page would overflow, surface requests before the backlog."""
    from .mentions import needs

    def page(batch):
        # Reserve space for each sender, message id and potential reply snippet.
        used = 0
        for i, m in enumerate(batch[:limit]):
            used += len(m.content) + (180 if m.reply_to else 60)
            if i and used > chars:
                return batch[:i]
        return batch[:limit]

    pending = store.unread(board_id, reader, limit=limit + 1, active_only=True)
    batch = page(pending)
    more = len(batch) < len(pending)
    if more:
        candidates = store.unread(board_id, reader, limit=None, wake_only=True)
        urgent = needs(store, board_id, reader, candidates)
        if urgent:
            batch = page(sorted(urgent, key=lambda m: m.author != USER))
            store.record_wake_delivery(board_id, reader, [m.id for m in batch])
            return batch, True
    if batch:
        store.set_cursor(board_id, reader, batch[-1].id)
    return batch, more


def _log_chars(log: list[Message]) -> int:
    return sum(len(m.content) for m in log)


def needs_compaction(store: Store, board: Board) -> bool:
    log = store.log_after(board.id, board.summary_through)
    return len(log) > KEEP_RAW and _log_chars(log) >= COMPACT_AFTER_CHARS


def compact(store: Store, board_id: str, client=None, force: bool = False) -> bool:
    """Fold all but the newest KEEP_RAW log entries into the summary. Returns True if it ran.

    force: ignore the cooldown left by a failed attempt (used by the CLI's manual compact)."""
    if force:
        store.release_compaction(board_id)
    if not store.claim_compaction(board_id):
        return False  # another session is on it, or a recent attempt failed (cooldown)
    try:
        board = store.get_board(board_id)
        log = store.log_after(board_id, board.summary_through)
        to_fold = log[:-KEEP_RAW] if len(log) > KEEP_RAW else []
        if not to_fold:
            store.release_compaction(board_id)
            return False
        if client is None:
            import anthropic  # imported lazily: hooks render views without paying for the SDK import

            client = anthropic.Anthropic(
                api_key=env("HUDDLEHUT_ANTHROPIC_API_KEY"), timeout=JOIN_TIMEOUT, max_retries=0
            )
        prompt = (
            f"Project: {board.project}\nGoal: {board.goal or '-'}\n\n"
            f"<previous_summary>\n{board.summary or '(none)'}\n</previous_summary>\n\n"
            f"<new_entries>\n{render_entries(store, to_fold)}\n</new_entries>"
        )
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={"effort": "low"},
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError(f"model declined to summarize: {response.stop_details}")
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if not text:
            raise RuntimeError(f"empty summary (stop_reason={response.stop_reason})")
        store.save_summary(board_id, text, to_fold[-1].id)
        return True
    except Exception as e:
        store.release_compaction(board_id, f"{type(e).__name__}: {e}")
        raise


def _age(seconds: float) -> str:
    return f"{int(seconds // 60)}m" if seconds < 5400 else f"{int(seconds // 3600)}h"


def presence_tag(p: dict | None, now: float | None = None) -> str:
    """' (left 5m)' / ' (idle 40m)' / '' so readers know whether an owner is still around."""
    if not p:
        return ""
    now = now or time.time()
    if p["state"] == "left":
        return f" (left {_age(now - p['seen_at'])})"
    if now - p["seen_at"] > IDLE_AFTER:
        return f" (idle {_age(now - p['seen_at'])})"
    return ""


def render_files(store: Store, board_id: str, per_agent: int = 8) -> str:
    """The shared inventory, one line per agent: who is working on which files."""
    claims = store.claims(board_id)
    if not claims:
        return ""
    seen = store.presence(board_id)
    names = store.labels(board_id)
    by_agent: dict[str, list[str]] = {}
    for c in claims:
        by_agent.setdefault(c["agent"], []).append(c["path"] + (" (locked)" if c.get("locked") else ""))
    lines = [
        f"{names.get(agent, agent)}{presence_tag(seen.get(agent))}: {', '.join(paths[:per_agent])}"
        + (f" +{len(paths) - per_agent} more" if len(paths) > per_agent else "")
        for agent, paths in by_agent.items()
    ]
    return "Files:\n" + "\n".join(lines)


def task_line(m: dict, names: dict, *, details: bool = False) -> str:
    """Keep ordinary checklists short. Expanded tasks show who can act next."""
    bits = [m["state"]] if details or m["owner"] or m["depends_on"] else []
    for role in ("owner", "reviewer"):
        if m[role]:
            bits.append(f"{role} @{names.get(m[role], m[role])}")
        elif m.get("vacated_" + role):
            bits.append(f"{role} unassigned")
    if m["blocked_by"]:
        bits.append("waiting for " + ", ".join(f"m{i}" for i in m["blocked_by"]))
    elif details and m["depends_on"]:
        bits.append("after " + ", ".join(f"m{i}" for i in m["depends_on"]))
    if m["revision"]:
        bits.append(f"revision {m['revision']}")
    if m.get("discussion_id"):
        bits.append(f"thread #{m['discussion_id']}")
    suffix = f" [{', '.join(bits)}]" if bits else ""
    return f"m{m['id']} {m['text']}{suffix}"


def render_progress(store: Store, board_id: str) -> str:
    """Milestones toward the board's goal: "Progress 1/3, todo: m7 lexer spans; m9 parser tests"."""
    ms = store.milestones(board_id)
    return _progress(ms, store.labels(board_id) if ms else {})


def _progress(ms: list[dict], names: dict) -> str:
    if not ms:
        return ""
    todo = [m for m in ms if not m["done_at"]]
    rest = ("todo: " + "; ".join(task_line(m, names) for m in todo)) if todo else "all milestones done"
    return f"Progress {len(ms) - len(todo)}/{len(ms)}, {rest}"


def personal_goal(member: dict, *, setup: bool = False) -> str:
    notice = member["goal_notice"]
    instructions = ('Use goal(agent="me") for native goal setup.' if not setup else
                    "If authorized and native goal tools are available, call get_goal first. "
                    "Only when empty, call create_goal with this objective and verify using get_goal. "
                    "Never change an existing goal. Otherwise keep this objective on the board. "
                    f"After verifying the outcome, call goal(complete={notice}).")
    return f"Your Huddle Hut goal #{notice}: {member['objective']}\n{instructions}"


def _focused_tasks(tasks, reader, seen, names, leads):
    todo = [t for t in tasks if t["state"] != "done"]
    if not todo:
        return ""
    mine = {t["id"]: t for t in todo if reader in (t["owner"], t["reviewer"])}
    deps = {mid for t in mine.values() for mid in t["blocked_by"]}
    left = {agent for agent, p in seen.items() if p["state"] == "left"}
    labels = {a: n + (" (left)" if a in left else "") for a, n in names.items()}
    focus = dict(mine)
    focus.update((t["id"], t) for t in todo if t["id"] in deps)
    if reader in leads:
        focus.update((t["id"], t) for t in todo
                     if not t["owner"] or t.get("vacated_reviewer") or t["owner"] in left or t["reviewer"] in left)
    lines = [f"{len(todo)} open tasks. Use task() for all, task(id=...) for evidence."]
    for index, t in enumerate(focus.values()):
        line = task_line(t, labels, details=True)
        if sum(map(len, lines)) + len(line) > 1300:
            lines.append(f"{len(focus) - index} more relevant tasks.")
            break
        lines.append(line)
    return "\n".join(lines)


def _handoff(store, board_id, reader, parts, tasks, seen, names, opened, recent, leads):
    """A bounded index into the board. Never advance a returning reader's inbox from a preview."""
    from .mentions import needs

    members = [a for a, p in seen.items() if p["state"] == "active"]
    members.sort(key=lambda a: -seen[a]["seen_at"])
    if members:
        extra = f" (+{len(members) - 10} others)" if len(members) > 10 else ""
        parts.append("Huddlers: " + ", ".join(names[a] for a in members[:10]) + extra)
    if focus := _focused_tasks(tasks, reader, seen, names, leads):
        parts.append(focus)
    if store.unread(board_id, reader, limit=1, active_only=True):
        urgent = needs(store, board_id, reader, store.unread(board_id, reader, limit=None, wake_only=True))
        ids = ", ".join(f"#{m.id}" for m in urgent[:8])
        parts.append("Unread: call read_messages()" + (f" for requests including {ids}" if ids else ""))

    requests = needs(store, board_id, reader, opened)[::-1]
    requests += [m for m in reversed(opened) if m.author == reader]
    if len(opened) > len(requests):
        parts.append(f"{len(opened)} open items. Check read_messages(check_questions=True) before asking.")
    guidance = store.handoff_messages(board_id, reader)
    # Include the precise scope of an approval, even if it predates the most recent update window.
    parents = store.messages_by_id(board_id, [m.reply_to for m in guidance if m.reply_to])
    scopes = {m.id: m for m in parents if m.kind == "approval"}
    reviewing = {t["owner"] for t in tasks if t["reviewer"] == reader and t["state"] == "review"}
    evidence = [m for m in reversed(recent) if m.kind in ("result", "deadend") and m.delivery != "fyi"
                and m.author not in reviewing and m.target in (None, reader)][:2]
    # Preserve whole decisions and scopes. Overflow links to the exact post instead of truncating it.
    user = [m for m in guidance if m.author == USER]
    priority = {m.id: m for m in user[:1] + guidance[:1] + requests + guidance + evidence}
    remaining = HANDOFF_CHARS - sum(map(len, parts)) - 240
    omitted = []
    messages = list(priority.values())
    for m, line in zip(messages, entry_lines(store, messages, reply_context=False)):
        scope = scopes.get(m.reply_to)
        if scope:
            line = fmt_message(scope, name=names.get(scope.author)) + "\n" + line
        if len(line) + 1 <= remaining:
            parts.append(line)
            remaining -= len(line) + 1
        else:
            omitted.extend([scope.id, m.id] if scope else [m.id])
    if omitted:
        parts.append(f"{len(omitted)} omitted. Check full posts before acting: read_messages(ids={omitted[:8]})")
    parts.append("Use read_messages(ids=[...]) to verify scope and files() for shared paths.")


def render_view(store: Store, board: Board, *, reader: str | None = None) -> tuple[str, int]:
    """The joiner's view and the board's newest message id."""
    last_id = store.max_message_id(board.id)
    open_items = store.open_items(board.id)
    seen = store.presence(board.id)
    names = store.labels(board.id)

    def label(agent: str) -> str:  # "mochi (opus 5.5)": the model shows in the roster only
        model = short_model((seen.get(agent) or {}).get("model"))
        return names.get(agent, agent) + (f" ({model})" if model else "")

    head = f"{board.name} [{board.project}]" + ("" if board.status == "open" else f" ({board.status})")
    parts = [head + (f" goal: {board.goal}" if board.goal else "")]
    leads = store.coordinators(board.id)
    if leads:
        parts.append("Coordinators: " + ", ".join("@" + names.get(a, a) for a in leads))
    if reader and seen.get(reader, {}).get("goal_notice"):
        parts.append(personal_goal(seen[reader]))
    tasks = store.milestones(board.id)
    if reader:
        recent, total = store.recent_messages(board.id, MAX_LOG)
        chars = _log_chars(recent) + sum(len(t["text"]) + 60 for t in tasks if t["state"] != "done")
        if total > MAX_LOG or chars > HANDOFF_CHARS:
            _handoff(store, board.id, reader, parts, tasks, seen, names, open_items, recent, leads)
            parts.append(f"last_id={last_id}")
            return "\n".join(parts), last_id

    statuses = store.current_statuses(board.id)
    log = store.log_after(board.id, board.summary_through)

    note_ids = [m.id for m in log if m.kind == "note"]
    hidden_notes = set(note_ids[:-NOTES_SHOWN]) if len(note_ids) > NOTES_SHOWN else set()
    log = [m for m in log if m.id not in hidden_notes]
    unsummarized = max(0, len(log) - MAX_LOG)  # only non-zero if summarizing failed
    log = log[unsummarized:]

    progress = _progress(tasks, names)
    if progress:
        parts.append(progress)
    now = time.time()
    staying = sorted(((a, p) for a, p in seen.items() if p["state"] != "left"), key=lambda kv: -kv[1]["seen_at"])
    here = [label(a) for a, p in staying if now - p["seen_at"] <= IDLE_AFTER]  # who's here now
    idle = len(staying) - len(here)
    if here or idle:
        parts.append("Huddlers: " + (", ".join(here) or "nobody active")
                     + (f" (+{idle} idle; @name wakes one)" if idle else ""))
    user = store.user_name()
    if user != "user":
        parts.append(f"User: {user} (@{user} or @user)")
    statuses = [m for m in statuses if (seen.get(m.author) or {}).get("state") != "left"]  # gone: not "now"
    if statuses:
        parts.append("Now:\n" + "\n".join(
            f"#{m.id} {label(m.author)}{presence_tag(seen.get(m.author))}: {m.content}" for m in statuses))
    inventory = render_files(store, board.id)
    if inventory:
        parts.append(inventory)
    if open_items:
        # flag open promises whose author is gone: someone else has to pick them up
        lines = [
            entry.replace(f" {names.get(m.author, m.author)}/",
                          f" {names.get(m.author, m.author)}{presence_tag(seen.get(m.author))}/", 1)
            if m.kind == "promise" else entry
            for entry, m in zip(entry_lines(store, open_items), open_items)
        ]
        parts.append("Open:\n" + "\n".join(lines))
    if board.summary:
        parts.append("Earlier:\n" + board.summary)
    if log:
        shown = {m.id for m in log} | {m.id for m in open_items}
        parts.append("Log:\n" + render_entries(store, log, shown))
    if hidden_notes or unsummarized:
        bits = [f"{len(hidden_notes)} older notes hidden"] if hidden_notes else []
        if unsummarized:
            bits.append(f"{unsummarized} older log entries not yet summarized")
        parts.append(f"({'; '.join(bits)}; read_messages(since_id={board.summary_through}) shows all)")
    if reader:
        # A preview can hide old notes and superseded statuses. Stop at the first unseen post.
        visible = {m.id for items in (statuses, open_items, log) for m in items}
        through = None
        for msg in store.unread(board.id, reader, limit=len(visible) + 1, active_only=True):
            if msg.id > last_id or msg.id not in visible:
                break
            through = msg.id
        if through is not None:
            store.set_cursor(board.id, reader, through)
    parts.append(f"last_id={last_id}")
    return "\n".join(parts), last_id


def join_board(db_path: Path | str, key: str | Pairing, client=None, *, reader: str | None = None) -> tuple[str, int]:
    """Render an agent's handoff without a model. The general CLI view may fold its log first."""
    store = Store(db_path)
    board = store.board_for_key(key)
    if not reader and board.status == "open" and needs_compaction(store, board):
        try:
            compact(store, board.id, client)
        except Exception:
            pass  # recorded as compact_error; the view falls back to a capped verbatim log
        board = store.get_board(board.id)
    return render_view(store, board, reader=reader)
