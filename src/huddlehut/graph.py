"""The board as a graph for the 3D view: who is here, what each is on, and who is waiting on whom."""

from __future__ import annotations

import os
import re
import sys
import threading
import time

from pydantic import BaseModel, Field

from .store import IDLE_AFTER, USER, Store, _message, env

RECENT = 3 * 3600  # a mention this recent still links two agents, faintly
NOISE = re.compile(r"`[^`]*`|https?://\S+|\S*/\S+|#\d+|\b[0-9a-f]{7,}\b|\([^)]*\)|@[\w-]+:?|\b(?:CLAIM|re)\b:?", re.I)


def short(text: str, most: int = 10, least: int = 5) -> str:
    """A status or ask in `least` to `most` words, from its first clauses, without ids, hashes, paths or code."""
    words: list[str] = []
    for clause in re.split(r"(?<=[.;:!?])\s|\n", NOISE.sub(" ", text)):
        words += [w.strip(".;:") for w in clause.split() if re.search(r"[A-Za-z0-9]", w) and "…" not in w]
        if len(words) >= least:
            break
    return " ".join(words[:most]).rstrip(",") + ("…" if len(words) > most else "")


class Plain(BaseModel):
    id: str
    plain: str = Field(description="What it says, in 5-10 everyday words a non-engineer gets at a glance")


class Plains(BaseModel):
    items: list[Plain]


PLAIN_MODEL = os.environ.get("HUDDLEHUT_MODEL", "claude-opus-5-5")
SYSTEM = """You rewrite terse status lines and requests that AI agents post while they work together, so the \
person who runs them understands each at a glance. For every item, write what the agent is doing or asking in \
5-10 plain, everyday words, like explaining to a smart friend outside the project. Keep the concrete thing (which \
test, which account, what it waits for); drop ids, hashes, file paths, codes and jargon. No full stop."""
_plain: dict[str, str] = {}  # posted text -> plain words, for the life of the viewer
_asked: set[str] = set()     # texts being rewritten or that failed, so each is asked about once
_lock = threading.Lock()


def _client():
    import anthropic  # lazy: only the 3D view pays for it
    return anthropic.Anthropic(api_key=env("HUDDLEHUT_ANTHROPIC_API_KEY"), timeout=60, max_retries=1)


def rewrite(texts: list[str], client=None) -> None:
    """Ask Claude for plain wording of these texts, once each; results land in the cache."""
    if not texts:
        return
    try:
        client = client or _client()
        items = "\n".join(f"<item id=\"{i}\">{t}</item>" for i, t in enumerate(texts))
        response = client.beta.messages.parse(
            model=PLAIN_MODEL, max_tokens=8000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            thinking={"type": "adaptive"}, output_config={"effort": "low"}, system=SYSTEM,
            messages=[{"role": "user", "content": items}], output_format=Plains)
        if response.stop_reason == "refusal" or response.parsed_output is None:
            raise RuntimeError(f"no rewrite (stop_reason={response.stop_reason})")
        with _lock:
            for item in response.parsed_output.items:
                if item.id.isdigit() and int(item.id) < len(texts):
                    _plain[texts[int(item.id)]] = item.plain.strip().rstrip(".")
    except Exception as e:  # the view keeps the trimmed wording
        print(f"[huddlehut] plain wording failed: {type(e).__name__}: {e}", file=sys.stderr)


def plain(text: str, most: int, wanted: list[str]) -> str:
    """Plain wording if Claude gave it, else the trimmed text (and ask for it once)."""
    with _lock:
        if text in _plain:
            return _plain[text]
        if text.strip() and text not in _asked:
            _asked.add(text)
            wanted.append(text)
    return short(text, most)


def board_graph(store: Store, board_id: str, wording: bool = True) -> dict:
    now, user = time.time(), store.user_name()
    names, seen = store.labels(board_id), store.presence(board_id)
    status = {m.author: m.content for m in store.current_statuses(board_id)}
    open_items = store.open_items(board_id)
    coordinators = set(store.coordinators(board_id))
    here = {a for a, p in seen.items() if p["state"] != "left" and a != USER}
    by_name = {names.get(a, a).lower(): a for a in here} | {user.lower(): USER, "user": USER}

    def targets(m) -> set[str]:
        if m.kind == "approval":
            return ({USER} | coordinators) - {m.author}
        found = {by_name[t] for t in re.findall(r"(?<![\w-])@([\w-]+)", m.content.lower()) if t in by_name}
        return found - {m.author}

    links: dict[tuple[str, str], dict] = {}
    for m in open_items:  # what an agent is waiting on: its open asks
        for t in targets(m):
            links.setdefault((m.author, t), {"source": m.author, "target": t, "kind": m.kind, "open": True,
                                             "ask": m.content, "id": m.id})
    recent = store._all("SELECT * FROM messages WHERE board_id = ? AND created_at > ? ORDER BY id DESC",
                        (board_id, now - RECENT))
    for m in map(_message, recent):  # recent talk, drawn faintly
        if m.author in here or m.author == USER:
            for t in targets(m):
                links.setdefault((m.author, t), {"source": m.author, "target": t, "kind": m.kind, "open": False,
                                                 "ask": m.content, "id": m.id})
    linked, wanted = {a for pair in links for a in pair}, []
    say = (lambda t, most: plain(t, most, wanted)) if wording and os.environ.get("HUDDLEHUT_PLAIN") != "0" \
        else (lambda t, most: short(t, most))
    nodes = [{"id": USER, "name": user, "user": True, "status": "", "idle": False, "coordinator": False}] + [
        {"id": a, "name": names.get(a, a), "status": say(status.get(a, ""), 10), "model": p.get("model") or "",
         "idle": now - p["seen_at"] > IDLE_AFTER, "coordinator": a in coordinators}
        for a, p in seen.items() if a in here and (now - p["seen_at"] <= IDLE_AFTER or a in linked)]
    shown = {n["id"] for n in nodes}
    shown_links = [dict(lk, ask=say(lk["ask"], 14)) for lk in links.values()
                   if lk["source"] in shown and lk["target"] in shown]
    if wanted:  # never wait on the model: the next refresh shows the plain words
        threading.Thread(target=rewrite, args=(wanted,), daemon=True).start()
    board = store.get_board(board_id)
    return {"board": board.name, "status": board.status, "nodes": nodes, "links": shown_links}
