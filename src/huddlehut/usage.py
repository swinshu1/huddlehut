"""Local, incremental accounting for linked sessions. Never retain conversation text."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from .store import IDLE_AFTER, USER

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


def scan(path: Path, state: dict, *, through: float | None = None, session: str | None = None) -> dict:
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
            if not (session and b'"session_meta"' in line) and not any(
                    key in line for key in (b'"token_count"', b'"turn_context"', b'"usage"')):
                continue
            try:
                record = json.loads(line)
                if session:
                    if record.get("type") == "session_meta":
                        state["own"] = record["payload"]["id"] == session
                    if not (record.get("sessionId") == session or state.get("own")):
                        continue
                if through is not None and record.get("type") in ("event_msg", "assistant", "turn_context"):
                    if datetime.fromisoformat(record["timestamp"]).timestamp() > through:
                        continue
                _consume(state, record)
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


def capture(sessions: Path, sid: str, link: dict, *, end: bool = False) -> None:
    """Checkpoint on demand and before unlink. A missing log must never block a hook."""
    if not link.get("me") or not re.fullmatch(r"b_[0-9a-f]{8}", link.get("board") or ""):
        return
    file = sessions.parent / "usage" / link["board"] / f"{_label(sid)}.json"
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        # The viewer and an exiting hook can scan the same log in separate processes.
        with file.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _checkpoint(file, sid, link, end)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return


def _checkpoint(file: Path, sid: str, link: dict, end: bool) -> None:
    try:
        saved = json.loads(file.read_text())
    except (OSError, ValueError):
        saved = {}
    # Ending a session in the viewer leaves its local hook linked. Keep the final
    # sample until that same session actually resumes, even if its log disappears.
    ended = saved.pop("ended", None)
    if ended is not None and link.get("active", 0) <= ended:
        return
    path = _transcript(sid, link)
    before = (saved.get("inode"), saved.get("offset"), saved.get("agent"), saved.get("unavailable"))
    unavailable = path.suffix != ".jsonl" or not path.is_file()
    if not unavailable:
        try:
            saved = scan(path, saved)
        except OSError:
            unavailable = True
    if not end and ended is None and before == (saved.get("inode"), saved.get("offset"), link["me"], unavailable):
        return
    saved.update(agent=link["me"], client=link.get("client", "unknown"), unavailable=unavailable)
    if end:
        saved["ended"] = link.get("active", 0)
    tmp = file.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(saved))
        tmp.replace(file)
    finally:
        tmp.unlink(missing_ok=True)


def capture_links(board: str, *, ending: str | None = None) -> set[str]:
    """Checkpoint local links for the board or one member ending a session in the viewer."""
    from . import hook

    linked = set()
    for link in hook.SESSIONS.glob("*.json"):
        state = hook.load(link.stem)
        if state.get("board") == board and (ending is None or state.get("me") == ending):
            capture(hook.SESSIONS, link.stem, state, end=ending is not None)
            linked.add(_label(link.stem))
    return linked


def _unique(root: Path, *patterns: str) -> Path | None:
    paths = [p for pattern in patterns for p in root.glob(pattern) if p.is_file() and not p.is_symlink()]
    return paths[0] if len(paths) == 1 else None


@lru_cache(maxsize=256)
def _source(client: str, minute: int):
    """An identity is a lookup hint only. Never search other conversations for board content."""
    name, _, sid = client.partition(":")
    if name == "claude-code" and sid.startswith("local_"):
        root = Path.home() / "Library/Application Support/Claude/claude-code-sessions"
        meta = _unique(root, f"*/*/local_{uuid.UUID(sid[6:])}.json")
        if not meta:
            return None
        sid = json.loads(meta.read_text())["cliSessionId"]
    sid = str(uuid.UUID(sid))
    if name == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        path = _unique(root, f"sessions/*/*/*/rollout-*-{sid}.jsonl", f"archived_sessions/rollout-*-{sid}.jsonl")
    elif name in ("claude", "claude-code"):
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        path = _unique(root, f"projects/*/{sid}.jsonl")
        name = "claude"
    else:
        return None
    return (name, sid, path) if path else None


def _has_marker(output, marker):
    # Code-mode clients can wrap a text result in an extra JSON content array.
    if isinstance(output, list):
        return any(_has_marker(part, marker) for part in output)
    if isinstance(output, dict):
        return any(_has_marker(output.get(k), marker) for k in ("text", "content", "result", "value"))
    if not isinstance(output, str) or marker not in output:
        return False
    if output.splitlines()[0] == marker:
        return True
    try:
        return _has_marker(json.loads(output), marker)
    except ValueError:
        return False


def _matches(path, sid, marker):
    """Require the exact session and a marker returned by a Huddle Hut call, not quoted text."""
    calls, own = set(), False
    # Code-mode calls may build the tool name from its namespace and a method variable.
    tool = re.compile(r"\bmcp__\w*huddlehut\w*__\w*")
    with path.open("rb") as f:
        for line in f:
            if not line.endswith(b"\n"):
                break
            if not (b'"session_meta"' in line or b'huddlehut' in line or marker.encode() in line):
                continue
            record = json.loads(line)
            event = record.get("payload") or {}
            if record.get("type") == "session_meta":
                own = event.get("id") == sid
                calls.clear()
            elif own and record.get("type") == "response_item":
                if event.get("type") in ("function_call", "custom_tool_call") and tool.search(
                        event.get("input") or event.get("name") or ""):
                    calls.add(event["call_id"])
                if event.get("type") in ("function_call_output", "custom_tool_call_output") and (
                        event.get("call_id") in calls and _has_marker(event.get("output"), marker)):
                    return True
            elif record.get("sessionId") == sid:
                for part in (record.get("message") or {}).get("content", []):
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "tool_use" and tool.fullmatch(part.get("name", "")):
                        calls.add(part["id"])
                    if part.get("type") == "tool_result" and part.get("tool_use_id") in calls and (
                            _has_marker(part.get("content"), marker)):
                        return True
    return False


@lru_cache(maxsize=256)
def _history(path, sid, marker, through, version):
    # Cache summaries and misses, never raw conversation data. Recheck when the file changes.
    if _matches(path, sid, marker):
        return summary(scan(path, {}, through=through, session=sid))


def _recover(board, agent, member, counted):
    client = member.get("client")
    try:
        if not client or not (source := _source(client, int(time.monotonic() // 60))):
            return None
        name, sid, path = source
        label = _label(sid)
        if label in counted or _label(client.partition(":")[2]) in counted:
            return None
        through = member["seen_at"] if member["state"] == "left" else None
        st = path.stat()
        data = _history(path, sid, f"[{board} you={agent}]", through, (st.st_ino, st.st_size, st.st_mtime_ns))
        if data:
            counted.add(label)
            return dict(session=label[:6], client=name, **data)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return None


def board_usage(board: str, members: dict | None = None) -> list[dict]:
    """Count each linked session once, including checkpoints retained after departure."""
    from . import hook

    cutoff = time.time() - IDLE_AFTER
    roster = {agent: "idle" if p["state"] == "active" and p["seen_at"] < cutoff else p["state"]
              for agent, p in (members or {}).items() if agent != USER}
    linked = capture_links(board)
    rows, counted = [], set()
    for file in (hook.SESSIONS.parent / "usage" / board).glob("*.json"):
        try:
            saved = json.loads(file.read_text())
            agent = saved["agent"]
            # A new session can reuse a departed agent's board identity.
            status = roster.get(agent, "active") if file.stem in linked and "ended" not in saved else "left"
            rows.append(dict(session=file.stem[:6], agent=agent, client=saved["client"], state=status, **summary(saved)))
            counted.add(file.stem)
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            continue
    known = {r["agent"] for r in rows}
    current = {r["agent"] for r in rows if r["state"] == roster.get(r["agent"])}
    for agent in roster.keys() - current:
        data = _recover(board, agent, members[agent], counted)
        if data or agent not in known:
            sample = data or dict(session=None, client=None, **summary({}))
            rows.append(dict(agent=agent, state=roster[agent], **sample))
    return sorted(rows, key=lambda r: (r["agent"], r["session"]))
