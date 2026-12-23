"""One wake service per machine for idle Codex agents.

Claude Code wakes an idle agent with its asyncRewake Stop hook. Codex hooks can't wake an idle thread,
so this process does it from outside. The registry is the hook links already on disk
(~/.huddlehut/sessions: which thread is which agent, its board, key and transcript). Every POLL seconds
the service checks idle linked Codex threads for new actionable posts. It signals the agent
through the local app server without copying posts into the chat.

Idle means not mid-turn: the transcript's latest task event is a completion (hook.thread_running), or,
without a readable transcript, its Stop hook ran after its last tool call. Agents waiting for user
input still receive directed user replies. A subagent is managed by its parent.

Exactly one runs per machine: it holds an exclusive lock on ~/.huddlehut/wake.lock. Codex's Stop and
SessionStart hooks and the viewer call ensure(), which starts it if nobody holds the lock. It exits
after LINGER seconds with no Codex thread to watch. Off with HUDDLEHUT_CODEX_WAKE=0.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path

from . import codex_wake, hook, mentions

POLL = float(os.environ.get("HUDDLEHUT_WAKE_POLL", "5"))
LINGER = float(os.environ.get("HUDDLEHUT_WAKE_LINGER", "900"))
CONCURRENCY = max(1, int(os.environ.get("HUDDLEHUT_WAKE_CONCURRENCY", "2")))


def _lock():
    """The service lock, held (an open file), or None if another process holds it."""
    hook.HOME.mkdir(parents=True, exist_ok=True)
    f = open(hook.HOME / "wake.lock", "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def running() -> bool:
    f = _lock()
    if f is None:
        return True
    f.close()  # closing releases it
    return False


def ensure() -> bool:
    """Start the service unless it's running or waking is off. Cheap: one lock attempt.
    Returns whether it started one."""
    if not codex_wake.enabled() or running():
        return False
    subprocess.Popen([sys.executable, "-m", "huddlehut.wake_service"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def codex_threads() -> list[tuple[str, dict]]:
    """Hook links of Codex threads that can be woken: (link key, state). Subagents are their parent's."""
    found = []
    for path in sorted(hook.SESSIONS.glob("*.json")) if hook.SESSIONS.is_dir() else []:
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        codex = state.get("client") == "codex" or (not state.get("client") and str(state.get("me", "")).startswith("codex"))
        if codex and not state.get("parent") and (state.get("hosted") or (state.get("board") and state.get("me"))):
            found.append((path.stem, state))
    return found


def _sessions() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def rollout_path(key: str, path: str) -> bool:
    file = Path(path)
    return file.is_relative_to(_sessions()) and file.match(f"rollout-*-{key}.jsonl")


def transcript_of(key: str, state: dict) -> str | None:
    """The thread's transcript: what its hooks recorded, else Codex's own file for that thread id
    ($CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl), so links made before hooks
    recorded transcripts are covered without waiting for the agent to act."""
    if state.get("transcript") and os.path.exists(state["transcript"]):
        return state["transcript"]
    found = sorted(_sessions().glob(f"*/*/*/rollout-*-{key}.jsonl"))
    return str(found[-1]) if found else None


def idle(key: str, state: dict) -> bool:
    path = transcript_of(key, state)
    if not path and state.get("transcript"):
        return False  # a known rollout disappeared while we checked
    running = hook.thread_running(path)
    # An interrupted transcript can end at task_started despite a later Stop or unload.
    ended = max(state.get("stopped_at", 0), state.get("unloaded_at", 0))
    if running and ended and ended >= state.get("active", 0):
        try:
            return os.path.getmtime(path) < ended
        except OSError:
            return False
    if running is not None:
        return not running
    return 0 < state.get("active", 0) <= ended


def due(store, links, busy=frozenset()) -> list[tuple[str, dict, list]]:
    """The threads to wake now, with the new posts that need their agent."""
    from .store import BoardError

    out, now = [], time.time()
    # Share a board snapshot only for this pass. A worker checks again before signalling.
    boards: dict[str, dict | None] = {}
    for key, state in links:
        if key in busy or state.get("hosted"):
            continue
        if max(state.get("waking_until", 0), state.get("retry_after", 0)) > now:
            continue
        board = state["board"]
        if board not in boards:
            boards[board] = None
            try:
                if store.get_board(board).status == "open":
                    boards[board] = {"presence": store.presence(board)}
            except BoardError:
                continue
        routing = boards[board]
        if routing is None or routing["presence"].get(state["me"], {}).get("state") == "left":
            if state.get("unloaded_at") and hook.load(key) == state:
                hook.unlink(key)
            continue
        if now < state.get("unloaded_at", 0) + POLL:
            continue
        path = state.get("transcript")
        if path and rollout_path(key, path):
            try:
                os.stat(path)
            except FileNotFoundError:  # Codex archived or deleted it, possibly before SessionEnd
                if hook.load(key) == state:
                    store.end_session(board, state["me"], by=state["me"], reason="ended", announce=False)
                    hook.unlink(key)
                continue
            except OSError:
                continue
        # A Stop hook can request a continuation that exits before reading. Allow one
        # external wake for the still-unread work, even if that hook already signalled it.
        pings = mentions.wake_requests(store, state, waiting=state.get("awaiting_user", False),
                                      after_id=state.get("woken", 0), routing=routing)
        if pings and idle(key, state):
            out.append((key, state, pings))
    return out


def _guest_ready(state: dict) -> bool:
    if (not state.get("hosted") or not codex_wake.enabled() or state.get("parent") or
            state.get("client") != "codex" or state.get("awaiting_user") or
            not 0 < state.get("active", 0) <= state.get("stopped_at", 0)):
        return False
    return time.time() >= max(state.get("waking_until", 0), state.get("retry_after", 0), state.get("unloaded_at", 0) + POLL)


def _guest_job(key: str, busy: set) -> None:
    from . import hosted_wake

    try:
        state = hook.load(key)
        if not _guest_ready(state):
            return
        path = state.get("transcript")
        if path and rollout_path(key, path) and not Path(path).exists():
            if hook.load(key) == state:
                hook.unlink(key)
            return
        if not idle(key, state):
            return
        pings = hosted_wake.pending(key, state)
        if pings:
            def still_due():
                return hook.load(key) == state and idle(key, state) and bool(hosted_wake.pending(key, state))

            codex_wake.wake(key, state, pings, still_due)
    except Exception as e:
        codex_wake.log(key, f"guest wake deferred: {type(e).__name__}")
    finally:
        busy.discard(key)


def _job(url: str, key: str, busy: set) -> None:
    from .store import Store

    try:
        state = hook.load(key)
        if not state or state.get("hosted"):
            return
        store = Store(url)  # the worker uses its own connection
        # A user turn may have started or read the ping while this job waited for a worker.
        for _, current, pings in due(store, [(key, state)]):
            def still_due():
                # A cold resume can take minutes. Recheck the original link and pending
                # work before posting a visible reminder, ignoring only our own guard.
                return hook.load(key) == current and bool(due(store, [(key, {**current, "waking_until": 0})]))

            codex_wake.wake(key, current, pings, still_due)
    except Exception as e:
        codex_wake.log(key, f"{type(e).__name__}: {e}")
    finally:
        busy.discard(key)


def tick(store, busy: set, pool: Executor, links=None, *, guest_pool: Executor | None = None) -> list[str]:
    """Schedule due local wakes and eligible guest checks. Return the scheduled link keys."""
    started = []
    links = codex_threads() if links is None else links
    for key, _, _ in due(store, links, busy):
        busy.add(key)
        pool.submit(_job, store.url, key, busy)
        started.append(key)
    for key, state in links:
        if key not in busy and _guest_ready(state):
            busy.add(key)
            (guest_pool or pool).submit(_guest_job, key, busy)
            started.append(key)
    return started


def serve() -> int:
    lock = _lock()
    if lock is None:
        return 0  # another one is running
    lock.seek(0)
    lock.truncate()
    lock.write(f"{os.getpid()}\n")
    lock.flush()
    from .store import Store

    store, busy = Store(), set()
    codex_wake.log("service", f"started, pid {os.getpid()}")
    quiet_since = time.time()
    # A slow or unavailable remote host must not delay local board wakes.
    with ThreadPoolExecutor(CONCURRENCY) as pool, ThreadPoolExecutor(CONCURRENCY) as guest_pool:
        while True:
            try:
                if links := codex_threads():
                    quiet_since = time.time()
                    tick(store, busy, pool, links, guest_pool=guest_pool)
                elif time.time() - quiet_since > LINGER:
                    break
            except Exception as e:  # keep serving: one bad link or a database hiccup isn't fatal
                codex_wake.log("service", f"{type(e).__name__}: {e}")
            time.sleep(POLL)
    codex_wake.log("service", "stopped: no Codex threads to watch")
    lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(serve())
