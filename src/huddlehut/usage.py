"""Local, incremental accounting for linked sessions. Never retain conversation text."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import uuid
from pathlib import Path

# Standard API USD per million tokens, 2026-12-17. Input, cache hit, output, short/long cache write.
# https://developers.openai.com/api/docs/pricing/ and https://platform.claude.com/docs/en/about-claude/pricing
_RATES = {
    "gpt-6.3-astra": (8, .40, 40, 10, 20),
    "gpt-6.2-astra": (8, .40, 40, 10, 20),
    "gpt-6.2-sol": (2, .10, 10, 2.5, 5),
    "gpt-6.1-terra": (1, .05, 5, 1.25, 2.5),
    "gpt-6-luna": (.10, .01, .50, .125, .25),
    "gpt-5.5": (5, .50, 30, 5, 5),
    "gpt-5.4": (2.50, .25, 15, 2.50, 2.50),
    "claude-fable-5-2": (8, .20, 40, 10, 16),
    "claude-mythos-5-2": (8, .20, 40, 10, 16),
    "claude-opus-5-5": (4, .20, 20, 5, 8),
    "claude-sonnet-5-5": (2, .10, 10, 2.5, 4),
    "claude-haiku-5-5": (.10, .01, .50, .125, .20),
    "claude-sonnet-5": (2, .20, 10, 2.5, 4),
    **{f"claude-opus-{v}": (5, .50, 25, 6.25, 10) for v in ("5", "4-8", "4-7", "4-6", "4-5")},
    **{f"claude-sonnet-{v}": (3, .30, 15, 3.75, 6) for v in ("4-6", "4-5", "4")},
    "claude-haiku-4-5": (1, .10, 5, 1.25, 2),
}


def _consume(state: dict, record: dict) -> None:
    kind, event = record.get("type"), record.get("payload") or {}
    if kind == "turn_context":
        state["model"] = _model(event.get("model"))
        return
    if kind == "event_msg" and event.get("type") == "token_count":
        # Codex snapshots are cumulative and include cache hits and reasoning.
        usage = (event.get("info") or {}).get("total_token_usage")
        if not usage:
            return
        model = state.get("model")
        hits, writes = usage.get("cached_input_tokens", 0), usage.get("cache_write_input_tokens", 0)
        current = [usage["input_tokens"] - hits - writes, hits, usage["output_tokens"], writes, 0]
        previous = state.get("previous", [0] * 5)
        if any(n < old for n, old in zip(current, previous)):
            # A cumulative counter restarted or was corrected. Its cost is ambiguous.
            state["incomplete"] = True
            previous = [0] * 5
    elif kind == "assistant":
        msg = record.get("message") or {}
        usage = msg.get("usage")
        if not usage or not msg.get("id"):
            return
        # Claude chunks can repeat one message's counters. Retain only the high-water marks.
        model = _model(msg.get("model"))
        writes = usage.get("cache_creation_input_tokens", 0)
        long = (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
        current = [usage.get("input_tokens", 0), usage.get("cache_read_input_tokens", 0),
                   usage.get("output_tokens", 0), writes - long, long]
        if not any(current):
            return
        seen = state.setdefault("seen", {})
        key = _label(msg["id"])
        previous = seen.get(key, [0] * 5)
        seen[key] = current = list(map(max, current, previous))
    else:
        return
    if not all(isinstance(n, int) and n >= 0 for n in current):
        raise ValueError("invalid usage")
    if kind == "event_msg":
        state["previous"] = current
    if current == previous:
        return
    totals = state.setdefault("models", {}).setdefault(model or "unknown", [0] * 5)
    for i, count in enumerate(current):
        totals[i] += count - previous[i]


def scan(path: Path, state: dict) -> dict:
    """Consume complete JSONL records only. Restart after truncation or replacement."""
    with path.open("rb") as f:
        st = os.fstat(f.fileno())
        if st.st_ino != state.get("inode") or st.st_size < state.get("offset", 0):
            state = {"inode": st.st_ino, "offset": 0}
        f.seek(state["offset"])
        for line in f:
            if not line.endswith(b"\n"):
                break
            state["offset"] += len(line)
            if not any(key in line for key in (b'"token_count"', b'"turn_context"', b'"usage"')):
                continue
            try:
                _consume(state, json.loads(line))
            except (ValueError, TypeError, KeyError, AttributeError):
                state["incomplete"] = True
    return state


def summary(state: dict) -> dict:
    models = state.get("models")
    if not models:
        return dict(models=[], input=None, cached=None, writes=None, output=None, usd=None, incomplete=True)
    fresh, cached, out, short, long = map(sum, zip(*models.values()))
    cost = None
    incomplete = bool(state.get("incomplete") or state.get("unavailable"))
    rates = {name: _RATES.get(re.sub(r"-20[0-9]{2}-?[0-9]{2}-?[0-9]{2}$", "", name)) for name in models}
    if not incomplete and all(rates.values()):
        cost = sum(n * rate for model, counts in models.items()
                   for n, rate in zip(counts, rates[model])) / 1_000_000
    return dict(models=list(models), input=fresh + cached + short + long, cached=cached, output=out,
                writes=short + long, usd=cost, incomplete=incomplete)


def _model(value: str | None) -> str:
    return value if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,79}", value or "") else "unknown"


def _label(identifier: str) -> str:
    return hashlib.sha256(identifier.encode()).hexdigest()[:16]


def _transcript(sid: str, link: dict) -> Path:
    from . import hook

    path = Path(link.get("transcript") or "")
    if parent := link.get("parent"):
        # A worker hook can carry the parent's path, even after the parent has left.
        parent_path = hook.load(parent).get("transcript")
        if str(path) == parent_path or (not parent_path and not path.stem.endswith(sid)):
            path = Path()
    if link.get("client") == "codex" and not path.is_file() and re.fullmatch(r"[0-9a-f-]{36}", sid):
        from .wake_service import transcript_of

        path = Path(transcript_of(sid, {}) or "")
    return path


def capture(sessions: Path, sid: str, link: dict) -> None:
    """Checkpoint on demand and before unlink. A missing log must never block a hook."""
    if not link.get("me") or not re.fullmatch(r"b_[0-9a-f]{8}", link.get("board") or ""):
        return
    file = sessions.parent / "usage" / link["board"] / f"{_label(sid)}.json"
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        # The viewer and an exiting hook can scan the same log in separate processes.
        with file.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _checkpoint(file, _transcript(sid, link), link)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return


def _checkpoint(file: Path, path: Path, link: dict) -> None:
    try:
        saved = json.loads(file.read_text())
    except (OSError, ValueError):
        saved = {}
    before = (saved.get("inode"), saved.get("offset"), saved.get("agent"), saved.get("unavailable"))
    unavailable = path.suffix != ".jsonl" or not path.is_file()
    if not unavailable:
        try:
            saved = scan(path, saved)
        except OSError:
            unavailable = True
    if before == (saved.get("inode"), saved.get("offset"), link["me"], unavailable):
        return
    saved.update(agent=link["me"], client=link.get("client", "unknown"), unavailable=unavailable)
    tmp = file.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(saved))
        tmp.replace(file)
    finally:
        tmp.unlink(missing_ok=True)


def board_usage(board: str) -> list[dict]:
    from . import hook

    for link in hook.SESSIONS.glob("*.json"):
        state = hook.load(link.stem)
        if state.get("board") == board:
            capture(hook.SESSIONS, link.stem, state)
    rows = []
    for file in (hook.SESSIONS.parent / "usage" / board).glob("*.json"):
        try:
            saved = json.loads(file.read_text())
            rows.append(dict(session=file.stem[:6], agent=saved["agent"], client=saved["client"], **summary(saved)))
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            continue
    return sorted(rows, key=lambda r: (r["agent"], r["session"]))
