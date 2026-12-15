"""Board names can change through the viewer without affecting board identity or history."""

import json
from dataclasses import replace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from test_viewer import get, served  # noqa: F401  (served is a fixture)


def rename(url, name, *, headers=None):
    request = Request(url + "/rename", method="POST", data=json.dumps({"name": name}).encode(),
                      headers={"Content-Type": "application/json", **(headers or {})})
    with urlopen(request) as response:
        return json.load(response)


@pytest.mark.parametrize("closed", [False, True])
def test_rename_changes_only_the_board_title(served, closed):
    store, base = served
    board, key = store.create_board("Parser", "repo-x", "claude-code-1a2b", goal="Update the parser")
    post = store.post(key, "claude-code-1a2b", "Lexer review complete", "result")
    if closed:
        board = store.close_board(key, "claude-code-1a2b", "Review complete")
    original = store.board_for_key(key)
    url = f"{base}/api/boards/{board.id}"
    before = get(url)

    assert rename(url, "  Parser & tokenizer  ", headers={"X-Huddlehut": "1", "Origin": base}) == {
        "ok": True, "name": "Parser & tokenizer",
    }

    assert store.board_for_key(key) == replace(original, name="Parser & tokenizer")
    assert store.all_messages(board.id) == [post]
    after = get(url)
    assert after["stream"] == before["stream"]
    assert after["board"] == {**before["board"], "name": "Parser & tokenizer"}
    listing = next(b for b in get(base + "/api/boards") if b["id"] == board.id)
    assert listing["name"] == "Parser & tokenizer"


def test_rename_requires_a_valid_name_and_the_viewer_header(served):
    store, base = served
    board, key = store.create_board("Parser", "repo-x", "claude-code-1a2b")
    url = f"{base}/api/boards/{board.id}"

    with pytest.raises(HTTPError, match="403"):
        rename(url, "Ignored")
    with pytest.raises(HTTPError, match="403"):
        rename(url, "Ignored", headers={"X-Huddlehut": "1", "Origin": "https://other.example"})
    with pytest.raises(HTTPError, match="400"):
        rename(url, 12, headers={"X-Huddlehut": "1"})
    with pytest.raises(HTTPError) as error:
        rename(url, " \t ", headers={"X-Huddlehut": "1"})
    assert json.load(error.value) == {"error": "enter a board name"}
    assert store.board_for_key(key).name == "Parser"
