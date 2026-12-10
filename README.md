# agent-bridge-mcp

[![tests](https://github.com/parttimegod/agent-bridge-mcp/actions/workflows/test.yml/badge.svg)](https://github.com/parttimegod/agent-bridge-mcp/actions/workflows/test.yml)

I run one coding agent as the orchestrator, and it hands work to others: Codex CLI, Antigravity, a second Claude Code account and its own sub-agents. Done by hand, this goes wrong in the same few ways. Two writers edit one folder. A task goes to a provider whose quota ran out an hour ago. A worker returns an empty answer that looks like success. Nobody checks the result before it is merged.

agent-bridge-mcp (version 0.5.0) is an MCP server that handles those cases in one place. The orchestrator writes task briefs, the bridge plans and routes them, and for bridge jobs it runs the acceptance check itself.

## What a run looks like

The orchestrator calls `plan_dispatch` with a list of task briefs. This is one of them (all values are an example):

```json
{
  "id": "slugify",
  "goal": "Add a slugify() helper that turns titles into URL slugs. Turkish letters must map to ASCII.",
  "inputs": ["src/text.py", "tests/test_text.py"],
  "needs": ["read", "edit", "tests"],
  "size": "S",
  "output": "slugify() in src/text.py and tests for it",
  "done": "python -m pytest -q tests/test_text.py",
  "cwd": "C:/work/example-project",
  "owned_paths": ["src/text.py", "tests/test_text.py"]
}
```

The bridge validates the brief, scans it for secrets, picks a lane by capability, quota and cost, and saves a plan. `plan_dispatch` shows the lane, for instance `claude` in `auto` mode with the `haiku` model (`edit` mode cannot run tests, so a task that needs `tests` goes to `auto` or to Codex `workspace-write`). It also shows the worktree and branch, `task/<plan_id>-slugify`.

`run_dispatch` starts the plan and returns at once with a job id for each bridge job and a wait command. The results arrive when the jobs end. Each finished job record then holds:

- `checks`: the exit code and output tail of the `done` command, which the bridge ran when the worker ended. If it failed, the bridge already sent one fix round to the same department.
- `diff_stat`: the summary of the branch's diff.
- `outside_owned`: the files the worker changed outside `owned_paths`.

## Quick start

```bash
pip install -e .
cp config.example.json config.json
python server.py
```

`python server.py` can be replaced by the installed `agent-bridge-mcp` entry point. The install is editable from a checkout, because the server reads `playbook.md` and `departments.json` from beside `server.py`. Register it in your MCP client, for Claude Code with `claude mcp add agent-bridge -- python /absolute/path/to/agent-bridge-mcp/server.py`. The worker CLIs you want to use (`codex`, `agy`, `claude`) must already be installed and logged in. Edit `config.json` for your own models and accounts.

The Claude worker runs under its own profile folder (`~/.claude-worker` in `config.example.json`). Run `login-claude-worker.ps1` once to sign that profile in, otherwise the first Claude delegation returns `AUTH_REQUIRED`. To run the tests, install the dev extra with `pip install -e ".[dev]"` and run `python -m pytest -q`. Changes between versions are in [CHANGELOG.md](CHANGELOG.md).

Then ask your agent for `bridge_status` and `bridge_playbook`. The playbook is the working rule the orchestrator follows: when to work alone, how to plan, when to review.

## How it works

Planning comes first. `plan_dispatch` checks that every brief has `id`, `goal`, `inputs`, `needs`, `size`, `output` and `done`, and that a writer (a task that needs `edit`) also has `cwd`, `owned_paths` and a one-line `done` command. It returns lanes, estimated cost and warnings, and the plan stays valid for 3 hours. `run_dispatch` re-checks quota and starts the jobs in the background.

Routing uses what each department has been shown to do (`bridge_probe` tests this in temporary folders), its live 5-hour and weekly quota, and an estimated cost per size. The size `S`, `M` or `L` also picks the model tier and the time limit (10, 30 or 60 minutes). A direct call to a department whose quota is used up is refused with `COOLDOWN` before any process starts. Planned dispatch routes around a blocked department, and returns `NO_LANE` when nothing else can take the task. Work that fits the orchestrator's own sub-agents comes back as a `self` brief for it to run.

Every writer gets its own git worktree and branch. If the repository is too large for that, a bridge writer runs in the original checkout, one after another, and a `self` writer is refused (`REPO_TOO_LARGE`). When a bridge job ends, the bridge runs the `done` command. If it fails, one fix round goes to the same department. A `self` task returns to the orchestrator, which checks `done` itself. The orchestrator then sends a result back with `continue_job` or merges it. The playbook asks for a review by a second model family before any branch is merged.

Reviews can use a jury. `jury: 2` or `3` on a read task sends the same brief to different model families and collects their reports. When the reports are long, a summary job lists what they share and where they differ. A juror that fails is replaced once on another department.

The secrets guard (`secrets_guard.py`) scans each brief, the first 256 KB of every input file and the `.env` files in the working folder. If it finds a key, a token or a credential path, the task is marked `private_data` and cannot go to Codex or Antigravity.

The full reference is in [docs/reference.md](docs/reference.md). A Turkish version of this page is [README.tr.md](README.tr.md).

## What running it taught me

The bridge keeps dated notes about each worker as I work. The ones quoted here are copied word for word in [docs/field-notes.md](docs/field-notes.md).

- 2026-11-18: a ten-agent workflow on the most expensive model, plus one long session, used a whole 5-hour quota window in 40 minutes. Since then sub-agents run on cheaper models, and the bridge prices every task before it starts. This one comes from my own working rules, and the notes file records it too.
- 2026-12-09: Codex as a review juror gave 12 findings on a 250-line diff, 7 of them actionable, including a swallowed quoted-newline record that the Sonnet juror missed.
- 2026-12-08: Antigravity as a juror found 1 issue on a 2.4k-line diff where Codex found 14 real ones, and called areas clean that were not. I use it as a second juror, never as the only reviewer.
- 2026-12-08: when the fix note listed each item, the writers fixed only those and never opened the attached reports. Now the brief puts the reports first and the note holds only scope decisions.
- 2026-11-27: a fresh worker's own tests never caught the bugs that mattered. A second worker writing a brute-force reference from the spec before reading the code did, and so did a review by another model family.
- 2026-11-19: tests written by the worker that wrote the code passed 86 of 86 while every real Codex run was reported as failed. After any change to the bridge I run one real job per department.
- 2026-11-18: at that time a headless Antigravity run returned success with an empty answer when its turn stopped at a call that needed approval. Today the bridge denies shell and MCP calls by rule, resumes a cut turn once, and otherwise returns `PERMISSION_DENIED`. I still judge such runs by `files_changed`.
- 2026-11-23: several `check_agent_job` calls sent in one message run one after another. Wait on one job and pass `wait_seconds=0` for the rest.

## Numbers

These come from my own delegation log on one Windows machine, read with `bridge_stats` on 2026-12-11. They show one person's use, not a benchmark. The log covers the first four days of 0.5.0 (from 2026-12-06 23:10 UTC to 2026-12-10): 174 delegated runs, of which 170 were marked successful (97.7%). Four failed: two Codex runs cancelled by the orchestrator, one `QUOTA_EXHAUSTED` on the Claude worker and one `WORKER_ERROR` on Antigravity.

| Department | Runs | Finished | Empty output | Median duration | Recorded outcomes |
|---|---|---|---|---|---|
| Claude worker (separate account) | 105 | 104 | 0 | 146 s | 72 accepted, 19 fixed, 0 rejected |
| Codex | 42 | 40 | 2 | 232 s | 32 accepted, 8 fixed, 0 rejected |
| Antigravity | 27 | 26 | 1 | 154 s | 23 accepted, 0 fixed, 2 rejected |

The bridge refused 8 more calls before a run started, and these are not counted as runs: `COOLDOWN` 6 and `CWD_REQUIRED` 2. The whole log holds 847 entries (runs and refused calls) from 2026-11-18 to 2026-12-10, 665 before 0.5.0 and 182 since. "Accepted" means I merged the result as it came, "fixed" means it was merged after a correction round, and "rejected" means the branch was dropped.

For comparison, the 0.4.0 field report ([docs/field-report-2026-11.md](docs/field-report-2026-11.md)) covered the first three days of that version: 172 delegated runs, 88% finished.

## Limits

- Windows only. I develop and use it on Windows 11. The code has branches for other systems, but I have not tested them.
- Quota reading depends on CLI behaviour that can change: `agy -p /quota`, `claude -p /usage` and the Codex `app-server`. A reading older than 15 minutes counts as `unknown`, and `unknown` does not block a delegation.
- The unit tests replace the worker CLIs with fakes. Real CLI behaviour is covered only by daily use.
- A headless Antigravity run cannot ask for approval, so the bridge denies shell commands and most MCP tools for it.
- The secrets guard matches known patterns and file names, so a secret in another form is not caught. Claude workers get deny rules for credential files, but their shell cannot be filtered by path. Neither is a sandbox.
- A bridge worker cannot delegate onward (`AGENT_BRIDGE_MAX_DEPTH`), so a worker cannot test the bridge live.
- The model names in `departments.json` and `config.example.json` are the ones my subscriptions offer. Change them to yours.

## How this was built

AI coding agents wrote almost all of the code, and other agents reviewed it. I decided what the bridge should do, set the rules the agents work under, and I reviewed what came back and accepted or rejected it.

## License

MIT, see [LICENSE](LICENSE).
