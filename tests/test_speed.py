"""Speed guard: the viewer polls a board every few seconds under one lock, so a slow board() freezes
everything. A big board shaped like a real one (many idle agents, long unread backlogs, lots of
@-mentions) must still load quickly. Budgets are loose; a regression is usually 10x, not 10%."""

import time

from huddlehut import wake_service
from huddlehut.graph import board_graph
from huddlehut.viewer import Viewer

ACTIVE, IDLE, LEFT, POSTS = 10, 30, 150, 300  # the code before #62 took ~45 s here; now ~0.3 s


def _big_board(store):
    """Like the Muse board: ~190 identities over its life (most departed), idle agents with long backlogs,
    and mostly open questions that name nobody, so each is checked against every name on the board."""
    board, key = store.create_board("big", "p", "codex-0000")
    agents = [f"codex-{i:04x}" for i in range(ACTIVE + IDLE + LEFT)]
    for i, a in enumerate(agents):
        store.set_nickname(board.id, a, f"agent{i}")
        store.touch(board.id, a, cwd="/work")
    now = time.time()
    for i in range(POSTS):
        kind = ("question", "blocker", "note", "answer")[i % 4]
        text = f"checked packet {i:06x}; is lane {i % 9} ready for the next step?"
        if i % 10 == 0:
            text = f"@agent{i % ACTIVE} " + text
        store.db.execute("INSERT INTO messages (board_id, author, kind, content, created_at) VALUES (?, ?, ?, ?, ?)",
                         (board.id, agents[i % (ACTIVE + IDLE)], kind, text, now - (POSTS - i)))
    for a in agents[ACTIVE:ACTIVE + IDLE]:  # idle a long time: everything since is their backlog
        store.db.execute("UPDATE presence SET seen_at = ? WHERE board_id = ? AND agent = ?", (now - POSTS - 60, board.id, a))
    for a in agents[ACTIVE + IDLE:]:
        store.mark_left(board.id, a)
    return board


def test_a_big_board_loads_fast(store, monkeypatch):
    monkeypatch.setattr(wake_service, "ensure", lambda: None)
    board = _big_board(store)
    v = Viewer(store)
    v.board(board.id)                                   # warm up connections and caches
    t = time.perf_counter()
    v.board(board.id)
    took = time.perf_counter() - t
    assert took < 2.0, f"board() took {took:.1f}s on a {ACTIVE + IDLE}-agent, {POSTS}-post board"
    t = time.perf_counter()
    board_graph(store, board.id, wording=False)
    assert time.perf_counter() - t < 1.0
