"""Milestone dependencies and independent review. Store serializes changes per board."""

from __future__ import annotations

import json
import re
import time
from itertools import batched

from .store import IDLE_AFTER, MAX_POST_CHARS, SESSION_TIMEOUT, USER, BoardError, Store


def _state(task: dict) -> str:
    if task["done_at"] is not None:
        return "done"
    if task["vacated_owner"] or task["vacated_reviewer"]:
        return "unassigned"
    if task["blocked_by"]:
        return "blocked"
    if task["feedback"] is not None:
        return "changes"
    return "review" if task["submission"] is not None else "ready"


def _required(text: str, field: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise BoardError(f"{field} is required")
    if len(text.strip()) > MAX_POST_CHARS:
        raise BoardError(f"{field} can be at most {MAX_POST_CHARS} characters")
    return text.strip()


def _action(task: dict | None) -> tuple | None:
    if not task or not task["owner"] or task["state"] in ("done", "blocked", "unassigned"):
        return None
    target = task["reviewer"] if task["state"] == "review" else task["owner"]
    return target, task["state"], task["revision"]


def availability(store, board_id, members, tasks, pending, reachable=None):
    """Only the person with the next step is occupied by a milestone."""
    from .reach import STUCK_AFTER, reach_of

    assigned = {action[0] for task in tasks if (action := _action(task))}
    assigned.update(t["started_by"] for t in tasks if t.get("started_by"))
    now = time.time()
    result, routing = {}, {}
    for agent, p in members.items():
        age = now - p["seen_at"]
        if p["state"] == "left":
            result[agent] = "left"
        elif age > SESSION_TIMEOUT or (age > IDLE_AFTER and not p["cwd"]):
            result[agent] = "idle"
        elif p["waiting"] or agent in pending:
            result[agent] = "waiting"
        elif p["working"] or p["objective"] or agent in assigned:
            result[agent] = "busy"
        else:
            result[agent] = "free"
            if age > STUCK_AFTER:
                info = (reachable.get(agent, {}) if reachable is not None else
                        reach_of(store, board_id, agent, p, now, presence=members, routing=routing))
                if info.get("status") == "not responding":
                    result[agent] = "not responding"
                elif age > IDLE_AFTER and info.get("waiting"):
                    result[agent] = "idle"  # already pinged, no response yet
    return result


class Tasks:
    def __init__(self, store: Store, board_id: str):
        self.store = store
        self.board_id = board_id
        # A single snapshot keeps dependency states and their evidence consistent for readers.
        rows = store._all(
            "SELECT m.*, r.submission, r.feedback FROM milestones m LEFT JOIN milestone_reviews r"
            " ON r.milestone_id=m.id AND r.revision=m.revision AND r.invalidated_at IS NULL"
            " WHERE m.board_id=? ORDER BY m.position, m.id", (board_id,))
        self.items = {r["id"]: dict(r) for r in rows}
        self.notices = {}
        self.assignment_starts = {}
        for mid, task in self.items.items():
            self.notices[mid] = task.pop("notice_id")
            # Keep the old SQL assignments as guards for clients that treat NULL as open to anyone.
            for role in ("owner", "reviewer"):
                if task[f"vacated_{role}"]:
                    task[role] = None
            task["depends_on"] = json.loads(task["depends_on"])
            task["blocked_by"] = [d for d in task["depends_on"] if self.get(d)["done_at"] is None]
            task["state"] = _state(task)
            start = task.pop("self_assigned_after") or self.notices[mid] or 0
            if action := _action(task):
                agent = action[0]
                self.assignment_starts[agent] = min(start, self.assignment_starts.get(agent, start))

    def get(self, mid: int) -> dict:
        if type(mid) is not int or mid not in self.items:
            raise BoardError(f"no milestone {mid} on this board")
        return self.items[mid]

    def _member(self, name: str) -> str | None:
        if not isinstance(name, str):
            raise BoardError("use a board nickname, agent id or user")
        if name == "":
            return None
        value = name.strip().removeprefix("@")
        if value.lower() in (USER, self.store.user_name()):
            return USER
        members = self.store.presence(self.board_id)
        if value not in members and value == self.store.get_board(self.board_id).created_by:
            return value
        matches = [a for a, p in members.items() if p["state"] != "left"
                   and (a == value or p["nickname"] == value.lower())]
        if len(matches) != 1:
            raise BoardError(f"choose a current member of this board instead of {name!r}")
        return matches[0]

    def _plan(self, current: dict, owner, reviewer, depends_on) -> tuple:
        owner = current.get("owner") if owner is None else self._member(owner)
        reviewer = current.get("reviewer") if reviewer is None else self._member(reviewer)
        if (reviewer or current.get("vacated_reviewer")) and not (owner or current.get("vacated_owner")):
            raise BoardError("a reviewed milestone needs an owner")
        if reviewer and owner == reviewer:
            raise BoardError("owner and reviewer must be different")
        deps = current.get("depends_on", []) if depends_on is None else depends_on
        if not isinstance(deps, list) or any(type(d) is not int for d in deps):
            raise BoardError("depends_on must be a list of milestone ids")
        # Walk the proposed prerequisites before writing any edge. Only this task's edges change.
        pending, visited = list(deps), set()
        while pending:
            dep = pending.pop()
            if dep == current.get("id"):
                raise BoardError("milestone dependency cycle")
            if dep not in visited:
                visited.add(dep)
                pending.extend(self.get(dep)["depends_on"])
        return owner, reviewer, list(dict.fromkeys(deps))

    def add(self, text, by, owner, reviewer, depends_on) -> dict:
        if not isinstance(text, str):
            raise BoardError("milestone text must be a string")
        text = " ".join(text.split())[:300]
        if not text:
            raise BoardError("empty milestone")
        owner, reviewer, deps = self._plan({}, owner, reviewer, depends_on)
        pos = max((m["position"] for m in self.items.values()), default=0) + 1
        row = self.store._one(
            "INSERT INTO milestones (board_id, text, position, created_by, created_at, owner, reviewer, depends_on)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (self.board_id, text, pos, by, time.time(), owner, reviewer, json.dumps(deps)))
        return self._updated(row["id"], by)

    def _check_handoff(self, task, by, owner, reviewer, deps):
        if deps != task["depends_on"]:
            raise BoardError("a handoff cannot change prerequisites")
        members = self.store.presence(self.board_id)
        for role, new in (("owner", owner), ("reviewer", reviewer)):
            state = members.get(new, {}).get("state")
            if new != task[role] and state != "active":
                raise BoardError(f"coordinators must assign the {role} to a current board member")
        if reviewer != task["reviewer"]:
            # Earlier submissions still belong to their author after an ownership change.
            if by in (task["owner"], task["vacated_owner"], owner) or self.store._one(
                    "SELECT 1 FROM milestone_reviews WHERE milestone_id=? AND submitted_by=? LIMIT 1",
                    (task["id"], reviewer)):
                raise BoardError("ask the user to select an independent reviewer for this work")

    def configure(self, mid, by, owner=None, reviewer=None, depends_on=None) -> dict:
        task = self.get(mid)
        if task["done_at"] is not None:
            raise BoardError("reopen this milestone before changing it")
        controller = task["configured_by"] or task["created_by"]
        delegated = by not in (USER, controller)
        if delegated:
            by = self.store.coordinator_author(self.board_id, by)
            if not by:
                raise BoardError("ask the user, current assigner or a coordinator to reassign this milestone")
        plan = self._plan(task, owner, reviewer, depends_on)
        if plan == (task["owner"], task["reviewer"], task["depends_on"]):
            return task
        if delegated:
            self._check_handoff(task, by, *plan)
        self._invalidate(task)
        owner, reviewer, deps = plan
        former_owner = None if owner else task["vacated_owner"]
        former_reviewer = None if reviewer else task["vacated_reviewer"]
        self.store.db.execute("UPDATE milestones SET owner=?, reviewer=?, vacated_owner=?, vacated_reviewer=?,"
                              " depends_on=?, configured_by=?, started_by=? WHERE id=?",
                              (owner or former_owner, reviewer or former_reviewer, former_owner, former_reviewer,
                               json.dumps(deps), controller if delegated else by,
                               task["started_by"] if owner == task["owner"] else None, mid))
        return self._updated(mid, by)

    def vacate(self, agent=None, *, reopening=None) -> list[int]:
        """Release unfinished assignments without notifying anyone during upgrades or partial handoffs."""
        left = {agent} if agent else {a for a, p in self.store.presence(self.board_id).items() if p["state"] == "left"}
        candidates = [reopening] if reopening else (t for t in self.items.values() if t["done_at"] is None)
        work = []
        for task in candidates:
            roles = [r for r in ("owner", "reviewer") if task[r] in left]
            if not roles:
                continue
            mid = task["id"]
            if not reopening:
                self._invalidate(task)
            self._retire(mid)
            changes = ", ".join(f"vacated_{r}={r}" for r in roles)
            # Losing the reviewer doesn't stop the owner's work.
            active = task["owner"] if "owner" not in roles and task["started_by"] == task["owner"] else None
            self.store.db.execute(f"UPDATE milestones SET {changes}, notice_id=NULL, started_by=? WHERE id=?", (active, mid))
            work.append(mid)
        return work

    def _invalidate(self, task):
        # Keep the revision number monotonic so delayed decisions cannot approve replacement work.
        if task["submission"] is not None:
            self.store.db.execute("UPDATE milestone_reviews SET invalidated_at=? WHERE milestone_id=? AND revision=?",
                                  (time.time(), task["id"], task["revision"]))

    def set_progress(self, mid, by, active) -> dict:
        task = self.get(mid)
        action = _action(task)
        if (not action or action[0] != by) and (active or task["started_by"] != by):
            raise BoardError("only the agent assigned the current step can start or pause it")
        started = by if active else None
        if task["started_by"] != started:
            self.store.db.execute("UPDATE milestones SET started_by=? WHERE id=?", (started, mid))
            task["started_by"] = started
            self.store.notify_goal_change(self.board_id, by)
        return task

    def submit(self, mid, by, evidence, revision=None) -> dict:
        task = self.get(mid)
        if task["state"] == "unassigned":
            raise BoardError("fill unassigned roles before submitting")
        if by != task["owner"] or not task["reviewer"]:
            raise BoardError("only the owner of a reviewed milestone can submit it")
        if revision is not None and (type(revision) is not int or revision != task["revision"]):
            raise BoardError(f"stale revision: check task(id={mid}) before submitting")
        if task["state"] == "review":
            if revision is None:
                raise BoardError(f"review pending: check task(id={mid}) and submit with its revision to replace it")
            self._invalidate(task)
        elif task["state"] not in ("ready", "changes"):
            raise BoardError(f"cannot submit a milestone in state {task['state']}")
        revision = task["revision"] + 1
        self.store.db.execute(
            "INSERT INTO milestone_reviews (milestone_id, revision, submitted_by, submitted_at, submission, reviewer)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (mid, revision, by, time.time(), _required(evidence, "evidence"), task["reviewer"]))
        self.store.db.execute("UPDATE milestones SET revision=? WHERE id=?", (revision, mid))
        return self._updated(mid, by)

    def review(self, mid, by, approve, feedback, revision) -> dict:
        task = self.get(mid)
        if by != task["reviewer"] or by == task["owner"]:
            raise BoardError("only the assigned independent reviewer can decide")
        if task["state"] != "review" or type(revision) is not int or revision != task["revision"]:
            raise BoardError("stale review: check the current submission and revision")
        if type(approve) is not bool:
            raise BoardError("approve must be true or false")
        now = time.time()
        self.store.db.execute(
            "UPDATE milestone_reviews SET reviewed_by=?, reviewed_at=?, approved=?, feedback=?"
            " WHERE milestone_id=? AND revision=?",
            (by, now, int(approve), _required(feedback, "feedback"), mid, revision))
        if approve:
            self.store.db.execute("UPDATE milestones SET done_by=?, done_at=? WHERE id=?", (task["owner"], now, mid))
        return self._updated(mid, by)

    def _dependents(self, mid):
        return [t for t in self.items.values() if mid in t["depends_on"]]

    def set_done(self, mid, by, done, *, override=False) -> dict:
        task = self.get(mid)
        if override and by != USER:
            raise BoardError("only the user can override milestone requirements")
        if done and not override:
            if task["state"] == "unassigned":
                raise BoardError("fill unassigned roles before finishing")
            if task["blocked_by"]:
                raise BoardError("milestone is blocked by unfinished prerequisites")
            if task["reviewer"]:
                raise BoardError("submit this milestone for independent review")
            if task["owner"] and by != task["owner"]:
                raise BoardError("only the owner can finish this milestone")
        if done:
            if task["done_at"] is not None:
                return task
            if override:
                self._invalidate(task)
            self.store.db.execute("UPDATE milestones SET done_by=?, done_at=?, started_by=NULL WHERE id=?", (by, time.time(), mid))
        else:
            if task["done_at"] is None:
                return task
            controller = task["configured_by"] or task["created_by"]
            if task["owner"] and (not by or by not in (USER, controller, task["owner"], task["reviewer"])):
                raise BoardError("only the user, current assigner, owner or reviewer can reopen assigned work")
            for child in self._dependents(mid):
                if not override and (child["started_by"] or child["state"] in ("done", "review", "changes")):
                    raise BoardError("a dependent milestone has started, submitted or completed work")
                if child["state"] in ("review", "changes"):
                    self._invalidate(child)  # Reopening a prerequisite requires fresh evidence.
            self._invalidate(task)
            self.store.db.execute("UPDATE milestones SET done_by=NULL, done_at=NULL WHERE id=?", (mid,))
            if task["owner"]:
                self.vacate(reopening=task)
        return self._updated(mid, by)

    def dependents(self, ids):
        return [mid for mid, task in self.items.items() if mid not in ids and ids.intersection(task["depends_on"])]

    def deletion_plan(self, refs):
        """Snapshot only selected goals and links that would change, so unrelated work can continue."""
        if not refs:
            raise BoardError("choose at least one goal to delete")
        goals, agents, ids = {}, {}, set()
        members = {}
        for value in refs:
            ref = str(value).strip().lower()
            if ref == "board":
                goal = self.store.get_board(self.board_id).goal
                if not goal:
                    raise BoardError("no shared goal on this board")
                goals[ref] = goal
            elif re.fullmatch(r"g[1-9][0-9]*", ref):
                if not members:
                    members = {f"g{p['goal_notice']}": p for p in self.store.presence(self.board_id).values()
                               if p["goal_notice"]}
                if ref not in members:
                    raise BoardError(f"no current agent goal {ref} on this board")
                p = members[ref]
                goals[ref] = p["objective"]
                agents[ref] = p["agent"]
            elif re.fullmatch(r"m?[1-9][0-9]{0,18}", ref):
                mid = int(ref.removeprefix("m"))
                goals[f"m{mid}"] = self.get(mid)["text"]
                ids.add(mid)
            else:
                raise BoardError("use milestone IDs (m7), agent goal IDs (g12), or board")
        unlink = self.dependents(ids)
        fields = ("state", "owner", "reviewer", "revision", "depends_on", "done_at")
        versions = {str(i): [self.items[i][key] for key in fields] for i in ids.union(unlink)}
        # Existing requests stay valid until a selected step actually starts.
        for i in ids.union(unlink):
            if started := self.items[i]["started_by"]:
                versions[str(i)].append(started)
        return {"goals": goals, "agents": agents, "unlink": unlink, "versions": versions}

    def apply_deletion(self, plan, by):
        goals = plan["goals"]
        if self.deletion_plan(goals) != plan:
            raise BoardError("goals changed. deny this request and ask for a new one")
        ids = {int(ref[1:]) for ref in goals if ref.startswith("m")}
        if ids:
            self.delete(ids, plan["unlink"], by)
        for ref, agent in plan["agents"].items():
            self.store._finish_agent_goal(self.board_id, by, agent, int(ref[1:]), notify=False)
        if "board" in goals:
            self.store.set_goal(self.board_id, "", by=by)
        elif not ids:  # Milestone deletion already sends one coordinator reminder.
            self.store.notify_goal_change(self.board_id, by, notified=plan["agents"].values())

    def delete(self, ids, unlink, by=USER):
        """Only drop prerequisite links explicitly shown to the user. Never delete dependents implicitly."""
        for mid in ids:
            self.get(mid)
        if (not isinstance(unlink, list) or any(type(i) is not int for i in unlink)
                or set(unlink) != set(self.dependents(ids))):
            raise BoardError("check dependent milestones before deleting")
        for child in unlink:
            deps = [d for d in self.get(child)["depends_on"] if d not in ids]
            self.store.db.execute("UPDATE milestones SET depends_on=? WHERE id=?", (json.dumps(deps), child))
        self.store.withdraw_deleted_milestones(self.board_id, ids)
        for batch in batched(ids, 500):
            slots = ",".join("?" for _ in batch)
            self.store.db.execute("UPDATE messages SET delivery='update' WHERE board_id=? AND id IN"
                                  f" (SELECT notice_id FROM milestones WHERE id IN ({slots}))", (self.board_id, *batch))
            self.store.db.execute(f"DELETE FROM milestones WHERE id IN ({slots})", batch)
        if unlink:
            self._updated(None, by)  # Removing a prerequisite can make an assigned task ready.
        else:
            self.store.notify_goal_change(self.board_id, by)

    def _retire(self, mid):
        if notice_id := self.notices.get(mid):
            self.store.db.execute("UPDATE messages SET delivery='update' WHERE id=? AND board_id=?",
                                  (notice_id, self.board_id))

    def _updated(self, mid, by) -> dict | None:
        # Finishing one task can release several others. Notify only newly actionable transitions.
        after = Tasks(self.store, self.board_id)
        notified = set()
        for key, task in after.items.items():
            action = _action(task)
            if action == _action(self.items.get(key)):
                continue
            self._retire(key)
            notice = None
            # Keep work already in progress when a missing reviewer or prerequisite returns.
            if task["started_by"] != task["owner"] or task["state"] in ("review", "done"):
                task["started_by"] = None
            if action and action[0] != by and not task["started_by"]:
                target, state, revision = action
                label = {"ready": "ready", "review": "review requested", "changes": "changes requested"}[state]
                msg = self.store.post_to(self.board_id, "huddlehut", f'm{key} r{revision} {label}. task(action="start", id={key})',
                                         "note", delivery="action", target=target)
                notice = msg.id
                notified.add(target)
            # Self-assignments have no notification. Keep the same boundary for old broadcasts.
            cutoff = self.store.max_message_id(self.board_id) if action and not notice else None
            self.store.db.execute("UPDATE milestones SET notice_id=?, self_assigned_after=?, started_by=? WHERE id=?",
                                  (notice, cutoff, task["started_by"], key))
        self.store.notify_goal_change(self.board_id, by, notified=notified)
        return after.get(mid) if mid is not None else None
