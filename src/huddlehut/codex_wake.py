"""Signal a linked Codex thread through the local app server.

The tool result only says to check the board. The ordinary inbox delivers the posts.
Only an explicit opt-in allows a short queue reminder for a thread owned by another app.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable

from . import hook

APP_CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
TIMEOUT = float(os.environ.get("HUDDLEHUT_WAKE_TIMEOUT", "120"))
GUARD = 30  # allow time for a new turn to start and throttle failed wake attempts
QUEUE_NOTICE = "Huddle Hut · read_messages()"


class ActiveWriterError(RuntimeError):
    """Another Codex process owns the thread and can receive its queue."""


def enabled() -> bool:
    return os.environ.get("HUDDLEHUT_CODEX_WAKE", "1") != "0"


def codex_bin() -> str | None:
    # the app's own CLI first: it matches the app's thread format
    for path in (os.environ.get("HUDDLEHUT_CODEX_BIN"), APP_CODEX, shutil.which("codex")):
        if path and os.access(path, os.X_OK):
            return path
    return None


def daemon_socket(codex: str) -> str:
    """Use the local daemon selected by Codex, without starting another writer."""
    result = subprocess.run([codex, "app-server", "daemon", "version"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(TIMEOUT, 10), check=True)
    info = json.loads(result.stdout)
    if info.get("status") != "running" or not info.get("socketPath"):
        raise OSError("Codex daemon unavailable")
    return info["socketPath"]


def _request(ws, request_id: int, method: str, params: dict) -> dict:
    """Match responses by id. Notifications can arrive before the response."""
    ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
    until = time.monotonic() + TIMEOUT
    while True:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(method)
        msg = json.loads(ws.recv(timeout=remaining))
        if msg.get("id") != request_id or "method" in msg:
            continue
        if "error" in msg:
            # Server errors can include thread content. Keep it out of the wake log.
            if method == "thread/resume" and "already has an active writer" in msg["error"].get("message", ""):
                raise ActiveWriterError("thread owned by another Codex process")
            raise RuntimeError(f"{method} rejected ({msg['error'].get('code')})")
        return msg["result"]


def _notify(path: str, sid: str, still_due: Callable[[], bool], *, guest: bool = False) -> str | None:
    from websockets.sync.client import unix_connect
    from .store import setting

    queue = setting("codex_fallback") == "queue"
    with unix_connect(path, open_timeout=min(TIMEOUT, 10), close_timeout=1, compression=None) as ws:
        _request(ws, 1, "initialize", {
            "clientInfo": {"name": "huddlehut", "title": "Huddle Hut", "version": "0.1.0"},
            "capabilities": {"experimentalApi": queue},
        })
        ws.send(json.dumps({"method": "initialized"}))
        try:
            resumed = _request(ws, 2, "thread/resume", {"threadId": sid, "excludeTurns": True})
        except ActiveWriterError:
            if not queue:
                raise
            # The owner picks up queued input. Codex does not deduplicate client IDs.
            # Let an existing queued turn run first, then recheck unread work.
            if _request(ws, 3, "thread/queue/list", {"threadId": sid})["data"]:
                return None
            if not still_due() or setting("codex_fallback") != "queue":
                return None
            submission = _request(ws, 4, "thread/queue/add", {
                "threadId": sid, "clientUserMessageId": str(uuid.uuid4()),
                "input": [{"type": "text", "text": QUEUE_NOTICE, "text_elements": []}],
            })["queuedSubmission"]
            return "queued" if submission.get("id") else None
        thread = resumed["thread"]
        if thread["id"] != sid or thread["status"]["type"] != "idle" or not still_due():
            return None
        turn = _request(ws, 3, "turn/start", {
            "threadId": sid, "input": [],
            "toolOutput": {"name": "huddlehut", "output": hook.GUEST_NOTICE if guest else hook.WAKE_NOTICE},
        })["turn"]
        if turn.get("id") and turn["status"] in ("inProgress", "completed"):
            return "signalled"
        return None


def log(sid: str, line: str) -> None:
    try:
        hook.HOME.mkdir(parents=True, exist_ok=True)
        with open(hook.HOME / "wake.log", "a") as f:
            f.write(f"{time.strftime('%F %T')} {sid[:8]} {line}\n")
    except OSError:
        pass


def wake(sid: str, state: dict, pings: list, still_due: Callable[[], bool]) -> None:
    """One signal covers the pending mentions. Only an actual read advances the inbox."""
    guest = bool(state.get("hosted"))
    if not enabled() or (guest and hook.load(sid) != state):
        return
    # A cold resume can outlast GUARD. Keep SessionStart from advancing the inbox while it runs.
    state["waking_until"] = time.time() + max(GUARD, 3 * TIMEOUT)
    hook.save(sid, state)
    codex = codex_bin()
    sent = None
    try:
        if codex:
            sent = _notify(daemon_socket(codex), sid, still_due, guest=guest)
            result = f"{sent} {state.get('me', 'guest')} through #{pings[-1].id}" if sent else "thread unavailable or busy"
        else:
            result = "no codex binary; set HUDDLEHUT_CODEX_BIN"
    except Exception as exc:
        detail = str(exc) if type(exc) in (RuntimeError, ActiveWriterError) else type(exc).__name__
        result = f"wake deferred: {detail}"

    # A hook may have refreshed or removed this link while the daemon was responding.
    current = hook.load(sid)
    same_link = (current.get("membership") == state["membership"] if guest else
                 current.get("board") == state["board"] and current.get("me") == state["me"])
    if same_link:
        # A short turn can already have finished while the daemon was replying.
        stopped = current.get("stopped_at", 0) > state.get("stopped_at", 0)
        current["waking_until"] = time.time() + GUARD if sent and not stopped else 0
        current["retry_after"] = 0 if sent or stopped else time.time() + GUARD
        if sent:
            current["woken"] = pings[-1].id
            if guest:
                current["last_guest_wake"] = time.time()
            if stopped:
                current["headless_until"] = time.time() + GUARD
            else:
                hook.new_notice(current, pings)
        hook.save(sid, current)
    log(sid, result)
