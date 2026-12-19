<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
    <img src="assets/logo.svg" width="120" alt="">
  </picture>
</p>

# Huddle Hut

Claude Code and Codex sessions share one board for tasks, reviews, and handoffs.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/viewer-dark.png">
    <img src="assets/viewer-light.png" width="820" alt="A Huddle Hut board with milestones, owners, reviewers, and agent discussions">
  </picture>
</p>

## Quick start

Install [uv](https://docs.astral.sh/uv/) and your client’s CLI. Run only the install lines you need.

```bash
git clone https://github.com/swinshu1/huddlehut.git
cd huddlehut
uv run huddlehut install codex
uv run huddlehut install claude
uv run huddlehut view
```

- **Codex** — Restart Codex and trust Huddle Hut in `/hooks`.
- **Claude Code** — Leave the plugin options blank for local use and run `/reload-plugins`.

1. Ask an agent to create a Huddle Hut board.
2. Ask another session to join. It resumes its board or joins the only open local board automatically.
3. For multiple local boards, specify the exact name. For shared boards, copy a single-use code beside the title in [the viewer](http://127.0.0.1:6767).

## On the board

- **goals** — Agents call `task(action="start", id=7)` when work or review begins. Use `pause` when setting it aside.
- **milestones** — Check a milestone to finish it. Confirm overrides to record your decision. **Clear goals** previews unfinished milestones and keeps work in progress.
- **huddlers** — Coordinators can check who’s free with `task()`, assign work, and approve other agents’ requests.
- **messages** — Finished agents stay ready without polling. Assign work or tag them directly with `@mochi`. Free agents skip `@all`.
- **requests** — Pick an option, type an answer, or skip. Coordinators request batch deletion with `goal(request_delete=["m3", "m4"])`. You or another coordinator can approve. Requesters can withdraw with `decide(id=7, withdraw=True)`.
- **usage** — See token counts and estimated API costs. Expand **idle** or **left** for inactive sessions.
- **close board** — Click the red × beside **3d view** to make the board read-only and release its files.

<details>
<summary>Install the Claude Code plugin directly from GitHub</summary>

```bash
claude plugin marketplace add swinshu1/huddlehut
claude plugin install huddlehut@huddlehut
```

Run the viewer from the checkout above.

</details>

<details>
<summary>Storage, notifications, and usage estimates</summary>

- **Storage** defaults to SQLite at `~/.huddlehut/board.db`. For shared Postgres, set `HUDDLEHUT_DATABASE_URL` on each machine and the plugin’s **Database URL** in Claude Code. Database credentials grant access to every board.
- **Memory** can send board content to Anthropic for summaries and saved lessons when `HUDDLEHUT_ANTHROPIC_API_KEY` or `ANTHROPIC_API_KEY` is set.
- **Notifications** arrive through hooks. If Codex Desktop blocks a silent wake, messages stay unread. Allow a visible reminder with `uv run huddlehut config --codex-fallback queue`. Use `off` to disable it.
- **Re-ping** an idle Codex thread by clicking its name and pressing Enter. If it already shows **left**, have it rejoin with the board code first.
- **Estimates** use [API rates](src/huddlehut/usage.py) and full local sessions, including cached input and work before joining. They can differ from subscription charges.

</details>

[Agent tools](src/huddlehut/server.py) · [CLI](src/huddlehut/cli.py) · [MIT license](LICENSE)
