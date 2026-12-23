"""Drive a shared board across real MCP conversations and the viewer's HTTP API."""

import time
from urllib.error import HTTPError

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client

from test_conversations import call, codex_meta
from test_goal import board_json, send, served  # noqa: F401
from test_mcp import _params


def test_review_and_handoff(served):
    store, base = served
    board, key = store.create_board("release", "parser", "user")
    url = f"{base}/api/boards/{board.id}/milestones"

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            owner, reviewer, packager = [codex_meta(f"T-{n}") for n in ("build", "review", "package")]
            for actor, nick in zip((owner, reviewer, packager), ("acorn", "mochi", "pebble")):
                await call(s, "join_board", actor, key=key, nickname=nick)
            mid = send(url, {"text": "Check parser.py for empty input", "owner": "acorn", "reviewer": "mochi"})["id"]
            after = send(url, {"text": "Package", "owner": "pebble", "depends_on": [mid]})["id"]
            assert "@you" in await call(s, "read_messages", owner)
            assert "@you" not in await call(s, "read_messages", packager)
            assert f"waiting for m{mid}" in await call(s, "task", packager)
            assert "blocked" in await call(s, "goal", packager, done=[after])
            assert "review" in await call(s, "goal", owner, done=[mid])
            assert "revision 1" in await call(s, "task", owner, action="submit", id=f"m{mid}", evidence="author claim")
            assert "@you" in await call(s, "read_messages", reviewer)
            for action in ("show", "history"):
                assert "author claim" not in await call(s, "task", reviewer, action=action, id=mid)
            result = await call(s, "task", reviewer, action="changes", id=mid, revision=1, evidence="empty input fails")
            assert "changes" in result
            assert "empty input fails" in await call(s, "task", owner, id=mid)
            assert "revision 2" in await call(s, "task", owner, action="submit", id=mid, evidence="fixed")
            decision = dict(action="approve", id=mid, evidence="empty input returns []")
            assert "stale" in await call(s, "task", reviewer, revision=1, **decision)
            check = send(url, {"text": "Verify package inputs", "owner": "mochi", "depends_on": [mid]})["id"]
            accepted = await call(s, "task", reviewer, revision=2, **decision)
            assert "done" in accepted and f"Ready for you: m{check}" in accepted
            assert "Progress 2/3" in await call(s, "goal", reviewer, done=[check])
            assert "author claim" in await call(s, "task", reviewer, action="history", id=mid)
            assert "@you" in await call(s, "read_messages", packager)
            assert "Progress 3/3" in await call(s, "goal", packager, done=[after])
            reviewed, packaged, _ = board_json(base, board.id)["milestones"]
            assert [entry["approved"] for entry in reviewed["history"]] == [False, True]
            assert reviewed["done"] and packaged["done"]

    anyio.run(run)


def test_milestone_progress_follows_the_active_handoff(served):
    store, base = served
    board, key = store.create_board("release", "parser", "user")
    url = f"{base}/api/boards/{board.id}/milestones"

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            owner, reviewer = codex_meta("T-build"), codex_meta("T-check")
            for actor, nick in ((owner, "ash"), (reviewer, "fig")):
                await call(s, "join_board", actor, key=key, nickname=nick)
            build = send(url, {"text": "Build", "owner": "ash", "reviewer": "fig"})["id"]
            ship = send(url, {"text": "Ship", "owner": "ash", "depends_on": [build]})["id"]

            def progress():
                return [m["started_by"] for m in board_json(base, board.id)["milestones"]]

            task = board_json(base, board.id)["milestones"][0]
            assert "error:" in await call(s, "task", owner, action="start", id=ship)
            assert "error:" in await call(s, "task", reviewer, action="start", id=build)
            await call(s, "task", owner, id=build)
            assert progress() == [None, None]
            await call(s, "task", owner, action="start", id=build)
            assert "in progress" in await call(s, "task", reviewer)
            assert progress() == [task["owner"], None]
            await call(s, "task", owner, action="pause", id=build)
            assert progress() == [None, None]
            await call(s, "task", owner, action="start", id=build)
            await call(s, "task", owner, action="submit", id=build, evidence="Build passed")
            assert progress() == [None, None]
            review = await call(s, "task", reviewer, action="start", id=build)
            assert "review in progress" in review and "Build passed" not in review
            assert progress() == [task["reviewer"], None]
            await call(s, "task", reviewer, action="approve", id=build, revision=1, evidence="Verified artifact")
            await call(s, "task", owner, action="start", id=ship)
            assert progress() == [None, task["owner"]]
            send(f"{url}/{ship}", {"owner": "fig"})
            assert progress() == [None, None]
            await call(s, "task", reviewer, action="start", id=ship)
            assert progress() == [None, task["reviewer"]]
            assert "Progress 2/2" in await call(s, "goal", reviewer, done=[ship])
            assert progress() == [None, None]

    anyio.run(run)


def test_coordinator_assigns_and_reassigns_active_work(served):
    store, base = served
    board, key = store.create_board("release", "parser", "user")
    url = f"{base}/api/boards/{board.id}"
    tasks = url + "/milestones"

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            actors = {name: codex_meta(f"T-{name}") for name in ("ash", "acorn", "fig", "maple", "pine")}
            for name, actor in actors.items():
                await call(s, "join_board", actor, key=key, nickname=name)
            ids = {name: agent for agent, name in store.nicknames(board.id).items()}
            lead = actors["ash"]
            build = send(tasks, {"text": "Build"})["id"]
            mid = send(tasks, {"text": "Verify build", "depends_on": [build]})["id"]
            send(tasks, {"text": "Ship", "depends_on": [mid]})
            configure = dict(action="configure", id=mid)
            send(url + "/coordinators", {"agents": [ids["ash"]]})

            async def check_availability(**expected):
                agents = board_json(base, board.id)["agents"]
                lines = (await call(s, "task", lead)).splitlines()
                for name, state in expected.items():
                    assert agents[ids[name]]["availability"] == state
                    assert any(line.startswith(state + ": ") and name in line.partition(": ")[2].split(", ")
                               for line in lines), lines

            for name in ("maple", "fig"):
                store.set_working(board.id, ids[name], False)
            # A stopped, linked agent can take the next assignment even after an hour of silence.
            store.touch(board.id, ids["maple"], cwd="/work")
            store.db.execute("UPDATE presence SET seen_at=? WHERE board_id=? AND agent=?",
                             (time.time() - 3600, board.id, ids["maple"]))
            await check_availability(maple="free", fig="free")
            assert not board_json(base, board.id)["agents"][ids["maple"]]["tag"]
            assert "error:" in await call(s, "task", lead, **configure, owner="acorn", depends_on=[])
            assert "blocked" in await call(s, "task", lead, **configure, owner="acorn", reviewer="pine")
            send(f"{tasks}/{build}", {"done": True})
            assigned = await call(s, "task", lead, **configure, owner="maple", reviewer="fig")
            assert "ready" in assigned and "owner @maple" in assigned and "reviewer @fig" in assigned
            await check_availability(maple="busy", fig="free")
            assert "@you" not in await call(s, "read_messages", actors["acorn"])
            assert "@you" in await call(s, "read_messages", actors["maple"])

            # Each decision releases only its own request. The ready owner still has work.
            for name, ask in (("maple", "Run staging build?"), ("maple", "Archive logs?"), ("fig", "Export report?")):
                await call(s, "post", actors[name], content=ask, kind="approval")
                store.set_working(board.id, ids[name], False)
            build_ask, logs, report = store.open_items(board.id)
            await check_availability(maple="waiting", fig="waiting")
            send(url + "/decide", {"id": logs.id, "approved": False})
            await check_availability(maple="waiting", fig="waiting")
            assert "ok #" in await call(s, "decide", lead, id=build_ask.id, approved=True)
            await check_availability(maple="busy", fig="waiting")
            send(url + "/decide", {"id": report.id, "approved": True})
            await check_availability(maple="busy", fig="free")
            assert not board_json(base, board.id)["waiting"]

            submit = dict(action="submit", id=mid)
            assert "revision 1" in await call(s, "task", actors["maple"], **submit, evidence="First build")
            store.set_working(board.id, ids["maple"], False)
            await check_availability(maple="free", fig="busy")
            assert "error:" in await call(s, "task", actors["acorn"], **configure, reviewer="pine")
            assert "ready" in await call(s, "task", lead, **configure, reviewer="pine")
            await check_availability(maple="busy", fig="free")
            send(url + "/coordinators", {"agents": []})
            assert "error:" in await call(s, "task", lead, **configure, reviewer="fig")
            _, check, ship = board_json(base, board.id)["milestones"]
            assert check["owner"] == ids["maple"] and check["reviewer"] == ids["pine"]
            assert check["configured_by"] == "user" and check["depends_on"] == [build]
            assert check["history"][0]["invalidated_at"] and ship["blocked_by"] == [mid]

            assert "revision 2" in await call(s, "task", actors["maple"], **submit, evidence="Rebuilt")
            approve = dict(action="approve", id=mid, evidence="Verified build")
            assert "independent reviewer" in await call(s, "task", actors["fig"], **approve, revision=2)
            assert "stale" in await call(s, "task", actors["pine"], **approve, revision=1)
            assert "done" in await call(s, "task", actors["pine"], **approve, revision=2)
            assert board_json(base, board.id)["milestones"][-1]["state"] == "ready"

    anyio.run(run)


def test_coordinator_replaces_departed_reviewer(served):
    store, base = served
    board, key = store.create_board("release", "parser", "user")
    url = f"{base}/api/boards/{board.id}"
    build = store.add_milestone(board.id, "Build", "user")["id"]
    store.set_milestone_done(board.id, build, "user")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            owner, creator, lead, backup = [codex_meta(f"T-{n}") for n in ("build", "review", "lead", "backup")]
            for actor, nick in ((owner, "acorn"), (creator, "fig")):
                await call(s, "join_board", actor, key=key, nickname=nick)
            await call(s, "task", creator, action="add", text="Check build", owner="acorn", reviewer="fig",
                       depends_on=[build])
            mid = store.milestones(board.id)[-1]["id"]
            send(url + "/milestones", {"text": "Ship", "owner": "acorn", "depends_on": [mid]})
            submit = dict(action="submit", id=mid)
            assert "revision 1" in await call(s, "task", owner, **submit, evidence="First build")
            await call(s, "leave_board", creator)
            assert "no board" in await call(s, "read_messages", creator)
            _, check, ship = board_json(base, board.id)["milestones"]
            assert check["state"] == "unassigned" and check["reviewer"] is None
            assert check["submission"] is None and check["history"][0]["invalidated_at"]
            assert check["history"][0]["submission"] == "First build" and ship["blocked_by"] == [mid]
            await call(s, "join_board", creator, key=key, nickname="fig")
            assert "reviewer unassigned" in await call(s, "task", creator, id=mid)
            assert "unassigned" in await call(s, "goal", owner, done=[mid])
            assert "unassigned" in await call(s, "task", owner, **submit, evidence="No review")
            await call(s, "join_board", lead, key=key, nickname="pebble")
            await call(s, "join_board", backup, key=key, nickname="ash")
            configure = dict(action="configure", id=mid)
            assert "error:" in await call(s, "task", lead, **configure, reviewer="pebble")

            view = board_json(base, board.id)
            assert view["coordinators"] == [] and "coordinator" not in view and "approvers" not in view
            ids = {info["name"]: a for a, info in view["agents"].items()}
            agents = [ids["pebble"], ids["ash"]]
            send(url + "/coordinators", {"agents": agents})
            view = board_json(base, board.id)
            assert set(view["coordinators"]) == set(agents)
            for actor in (lead, backup):
                assert "@you" in await call(s, "read_messages", actor)
                guide = await call(s, "task", actor)
                assert "You coordinate" in guide and "decide(" in guide and "reviewer unassigned" in guide
                assert "You coordinate" not in await call(s, "task", actor)
            assert "You coordinate" not in await call(s, "task", owner)
            assert "reviewer unassigned" in await call(s, "task", lead, **configure, reviewer="")
            assert "error:" in await call(s, "task", lead, **configure, reviewer="pebble", depends_on=[])
            assert "ready" in await call(s, "task", lead, **configure, reviewer="pebble")
            assert "@you" in await call(s, "read_messages", owner)
            assert "revision 2" in await call(s, "task", owner, **submit, evidence="Rebuilt")
            assert "revision 3" in await call(s, "task", owner, **submit, revision=2, evidence="Fixed build")
            approve = dict(action="approve", id=mid, evidence="Checked build")
            assert "stale" in await call(s, "task", lead, **approve, revision=2)
            assert "independent reviewer" in await call(s, "task", backup, **approve, revision=3)
            assert store.milestones(board.id)[-1]["blocked_by"] == [mid]
            assert "done" in await call(s, "task", lead, **approve, revision=3)
            _, reviewed, release = board_json(base, board.id)["milestones"]
            assert reviewed["id"] == mid and reviewed["depends_on"] == [build] and reviewed["reviewer"] == ids["pebble"]
            assert reviewed["history"][0]["invalidated_at"] and reviewed["history"][2]["approved"]
            assert release["depends_on"] == [mid] and release["state"] == "ready"

    anyio.run(run)


def test_coordinator_requests_milestone_deletion(served):
    store, base = served
    board, key = store.create_board("release", "parser", "user")
    url = f"{base}/api/boards/{board.id}"
    tasks = url + "/milestones"
    build = send(tasks, {"text": "Build"})["id"]
    check = send(tasks, {"text": "Verify build", "depends_on": [build]})["id"]
    keep = send(tasks, {"text": "Update docs"})["id"]

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            lead, member = codex_meta("T-lead"), codex_meta("T-member")
            for actor, nick in ((lead, "ash"), (member, "fig")):
                await call(s, "join_board", actor, key=key, nickname=nick)
            ids = {name: agent for agent, name in store.nicknames(board.id).items()}
            send(url + "/coordinators", {"agents": [ids["ash"]]})
            batch = [build, f"m{check}"]
            assert "error:" in await call(s, "goal", member, request_delete=batch)
            assert "error:" in await call(s, "goal", lead, request_delete=batch, done=[keep])
            assert not board_json(base, board.id)["waiting"]

            for approved in (False, True):
                assert "error:" not in await call(s, "goal", lead, request_delete=batch)
                request, = board_json(base, board.id)["waiting"]
                assert request["source"] == "approval" and request["author"] == ids["ash"]
                assert all(f"m{mid}" in request["content"] for mid in (build, check))
                assert "error:" in await call(s, "decide", lead, id=request["id"], approved=True)
                view = board_json(base, board.id)
                assert view["waiting"] == [request]
                assert [m["id"] for m in view["milestones"]] == [build, check, keep]
                assert not any(m["done"] for m in view["milestones"])
                send(url + "/decide", {"id": request["id"], "approved": approved})
                after = board_json(base, board.id)
                assert not after["waiting"]
                assert [m["id"] for m in after["milestones"]] == ([keep] if approved else [build, check, keep])

    anyio.run(run)


def test_coordinator_assigns_and_clears_agent_objectives(served):
    store, base = served
    board, key = store.create_board("release", "reports", "user", goal="Ship reports")

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            lead, backup, owner = codex_meta("T-lead"), codex_meta("T-backup"), codex_meta("T-owner")
            for actor, nick in ((lead, "acorn"), (backup, "fig"), (owner, "mochi")):
                await call(s, "join_board", actor, key=key, nickname=nick)
            ids = {name: agent for agent, name in store.nicknames(board.id).items()}
            url = f"{base}/api/boards/{board.id}/coordinators"
            send(url, {"agents": [ids["acorn"], ids["fig"]]})

            def assigned():
                return store.presence(board.id)[ids["mochi"]]

            objective = "Recheck PDF export"
            assert "error:" in await call(s, "goal", owner, agent="acorn", objective=objective)
            await call(s, "goal", lead, agent="mochi", objective=objective)
            first = assigned()["goal_notice"]
            assert store.get_message(first).target == ids["mochi"]
            assert "@you" in await call(s, "read_messages", owner)
            assert not assigned()["goal_read_at"]
            current = await call(s, "goal", owner, agent="me")
            assert objective in current and current.index("get_goal") < current.index("create_goal")
            assert "opened" in await call(s, "goal", lead, agent="mochi")
            assert objective in await call(s, "join_board", owner, key=key, nickname="mochi")
            assert "error:" in await call(s, "goal", lead, agent="mochi", objective="Check CSV")
            assert assigned()["objective"] == objective
            await call(s, "goal", owner, complete=first)
            assert not assigned()["objective"] and not assigned()["goal_notice"]

            await call(s, "goal", lead, agent="mochi", objective="Check CSV")
            second = assigned()["goal_notice"]
            assert "error:" in await call(s, "goal", owner, complete=first)
            assert assigned()["objective"] == "Check CSV" and second != first and not assigned()["goal_read_at"]
            await call(s, "leave_board", owner)
            for actor in (lead, backup):
                assert f"agent goal #{second}" in await call(s, "read_messages", actor)
            send(url, {"agents": [ids["fig"]]})
            assert "error:" in await call(s, "goal", lead, agent="mochi", objective="", goal_id=second)
            await call(s, "goal", backup, agent="mochi", objective="", goal_id=second)
            assert not assigned()["objective"] and not assigned()["goal_notice"]
            assert board_json(base, board.id)["board"]["goal"] == "Ship reports"

    anyio.run(run)


def test_passive_posts_and_user_review(served):
    store, base = served
    board, key = store.create_board("parser", "qa", "user")
    url = f"{base}/api/boards/{board.id}"

    async def run():
        async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            actor = codex_meta("T-author")
            await call(s, "join_board", actor, key=key, nickname="mochi")
            observer = codex_meta("T-reader")
            assert "(no tasks)" in await call(s, "task", observer, key=key)
            send(url + "/post", {"content": "@all new work"})
            assert "nothing new" in await call(s, "read_messages", observer)
            assert "nothing new" in await call(s, "read_messages", actor)
            await call(s, "post", actor, content="@user which calendar?", kind="question")
            question = store.open_items(board.id)[0]
            assert "which calendar?" in await call(s, "read_messages", observer, check_questions=True)
            send(url + "/post", {"content": "Use the warehouse calendar", "reply_to": question.id})
            context = await call(s, "read_messages", observer, check_questions=True)
            assert "Open requests:\n(none)" in context and "Use the warehouse calendar" in context
            assert "which calendar?" in context
            assert "nothing new" in await call(s, "read_messages", observer)
            assert "Use the warehouse calendar" in await call(s, "read_messages", actor)
            send(url + "/post", {"content": "@mochi archived", "delivery": "fyi"})
            send(url + "/post", {"content": "@mochi news", "delivery": "update"})
            messages = await call(s, "read_messages", actor)
            assert "news" in messages and "archived" not in messages and "@you" not in messages
            assert "archived" in await call(s, "read_messages", actor, since_id=0)
            send(url + "/post", {"content": "@mochi review", "delivery": "action"})
            assert "@you" in await call(s, "read_messages", actor)
            assert "ready" in await call(s, "task", actor, action="add", text="Ship", owner="mochi")
            mid = store.milestones(board.id)[0]["id"]
            assert "reviewer" in await call(s, "task", actor, action="configure", id=mid, reviewer="user")
            assert "revision 1" in await call(s, "task", actor, action="submit", id=mid, evidence="compiled")
            endpoint = f"{url}/milestones/{mid}"
            for body in ({"done": "false"}, {"done": True}, {"done": False, "delete": True},
                         {"approve": "false", "feedback": "ok", "revision": 1},
                         {"approve": True, "feedback": "ok", "revision": True}):
                with pytest.raises(HTTPError):
                    send(endpoint, body)
            send(endpoint, {"approve": True, "feedback": "checked output", "revision": 1})
            assert store.milestones(board.id)[0]["state"] == "done"

    anyio.run(run)


def test_answer_survives_rejoin_and_a_full_page_of_updates(served):
    store, base = served
    board, key = store.create_board("long project", "qa", "user")
    actor = codex_meta("T-long")

    async def run():
        for restart in (False, True):
            async with stdio_client(_params(store.url, "codex")) as (r, w), ClientSession(r, w) as s:
                await s.initialize()
                await call(s, "join_board", actor, key=key, nickname="ash")
                if not restart:
                    for i in range(500):
                        store.post(key, "codex-bbbb", f"update {i}", kind="status", delivery="update")
                    send(f"{base}/api/boards/{board.id}/post", {"content": "@ash use the revised plan"})
                    continue
                reply = await call(s, "read_messages", actor)
                assert "@you" in reply and "use the revised plan" in reply
                next_page = await call(s, "read_messages", actor)
                assert "nothing new" in next_page
                history = await call(s, "read_messages", actor, since_id=0)
                assert "read_messages(since_id=500)" in history
                assert "revised plan" in await call(s, "read_messages", actor, since_id=500)

    anyio.run(run)
