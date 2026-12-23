"""Keep guest sessions and cloudflared alive independently of the local viewer.

Only the sharing process owns the public listener. Viewers control it through a private
Unix socket. The socket name identifies the store, never a guest or a link.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

from .sharing import QuickTunnel, Sharing
from .store import BoardError, Store, is_postgres

COMMAND = [sys.executable, "-m", "huddlehut.sharing_service"]
IDLE_SECONDS = 10
_UNAVAILABLE = "Cannot reach guest sharing. Check the local viewer and try again."
_CHANGES = ("invite", "next", "revoke", "stop", "promote", "demote", "wake")


def _path(url):
    root = Path.home() / ".huddlehut" / "sharing"
    name = hashlib.sha256(url.encode()).hexdigest()[:24] + ".sock"
    if len(os.fsencode(root / name)) > 100:  # Short sockaddr_un on macOS.
        root = Path("/tmp") / f"huddlehut-sharing-{os.getuid()}"
    return root / name


def _private(directory):
    info = directory.lstat()
    if not directory.is_dir() or directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BoardError("Huddle Hut needs a private sharing directory owned by this user.")


class SharingClient:
    def __init__(self, store):
        self.url = store.url if is_postgres(store.url) else str(Path(store.url).resolve())
        self.path = _path(self.url)

    def _connect(self, start):
        deadline = time.monotonic() + 10
        launched = False
        while True:
            conn = socket.socket(socket.AF_UNIX)
            conn.settimeout(5)
            try:
                _private(self.path.parent)
                conn.connect(str(self.path))
                return conn
            except (FileNotFoundError, ConnectionRefusedError):
                conn.close()
            except BaseException:
                conn.close()
                raise
            if not start:
                return None
            if not launched:
                subprocess.Popen(COMMAND, env={**os.environ, "HUDDLEHUT_DATABASE_URL": self.url},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
                launched = True
            if time.monotonic() >= deadline:
                raise BoardError(_UNAVAILABLE)
            time.sleep(.05)

    def _call(self, action, bid=None, item=None):
        try:
            conn = self._connect(action == "invite")
            if conn is None:
                if action == "stop":
                    return {"ok": True}
                if action == "statuses":
                    return {}
                if action == "status":
                    return None
                raise BoardError("Sharing has ended. Take the board online to invite another guest.")
            # Only establishment is retried. Never replay a change after a lost response.
            with conn:
                if action in _CHANGES:
                    conn.settimeout(120)  # cloudflared startup can hold the change lock.
                conn.sendall(json.dumps([action, bid, item]).encode() + b"\n")
                with conn.makefile("rb") as reader:
                    result = json.loads(reader.readline())
            if "error" in result:
                raise BoardError(result["error"])
            return result["value"]
        except (OSError, ValueError, KeyError) as exc:
            raise BoardError(_UNAVAILABLE) from exc

    def statuses(self):
        return self._call("statuses")

    def status(self, bid):
        return self._call("status", bid)

    def change(self, bid, action, item=None):
        if action not in _CHANGES:
            raise ValueError
        return self._call(action, bid, item)


class _Control(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        sharing = self.server.sharing
        try:
            action, bid, item = json.loads(self.rfile.readline(65536))
            if action in ("status", "statuses"):
                with sharing.lock:
                    value = sharing.status(bid) if action == "status" else sharing.statuses()
            elif action in _CHANGES:
                # Never issue an invitation from a service already committed to exiting.
                with self.server.lifecycle:
                    if self.server.last_active is None:
                        raise BoardError("Guest sharing just stopped. Try again.")
                    self.server.last_active = time.monotonic()
                value = sharing.change(bid, action, item)
            else:
                raise ValueError
            result = {"value": value}
        except BoardError as exc:
            result = {"error": str(exc)}
        except (TypeError, ValueError):
            result = {"error": "Invalid guest access request."}
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            pass  # The viewer can exit during a request.


def serve(open_tunnel=QuickTunnel):
    store = Store()
    path = _path(store.url)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(path.parent)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # Another viewer won startup. Only the lock holder can replace a stale socket.
        path.unlink(missing_ok=True)
        sharing = Sharing(store, threading.Lock(), open_tunnel)
        try:
            with socketserver.ThreadingUnixStreamServer(str(path), _Control) as server:
                path.chmod(0o600)
                server.sharing = sharing
                server.timeout = .5
                server.lifecycle = threading.Lock()
                server.last_active = time.monotonic()
                while True:
                    server.handle_request()
                    with server.lifecycle:
                        if not sharing.idle():
                            server.last_active = time.monotonic()
                        elif time.monotonic() - server.last_active >= IDLE_SECONDS:
                            server.last_active = None
                            break
        finally:
            path.unlink(missing_ok=True)
            sharing.close()


if __name__ == "__main__":
    serve()
