# Changelog

## 0.5.0 - 2026-12-11

Added
- Planned dispatch: `plan_dispatch` builds a plan from a list of tasks and `run_dispatch` starts it.
- The orchestrator's own `self` lane: its sub-agents work beside the departments and receive briefs from the plan.
- Capability probing (`bridge_probe`) and routing by verified capability (`departments.json`, `capabilities.py`, `routing.py`).
- Live quota and cost: `bridge_budget` reads the quota windows, and cost estimates learn from finished jobs (`costs.py`).
- A git worktree and branch for each writer, so parallel writers do not touch the same files (`worktrees.py`). If the repository is too large to copy into a worktree, a bridge writer runs in the original checkout and a `self` writer is refused.
- A `done` command per task. For bridge jobs the bridge runs it when the writer finishes and allows one automatic fix round (`checks.py`); a `self` task returns to the orchestrator, which checks it.
- Jury reviews: several reviewers per task, a summary of shared findings and divergences, and one replacement for a juror that failed (`jury.py`).
- `continue_job` and automatic continuation when a job stops on a quota or login error (`transfer.py`).
- A secrets guard that keeps credentials and credential paths out of prompts for Codex and Antigravity (`secrets_guard.py`).
- `peek_agent_job`, `check_agent_job(wait_seconds=...)` and `bridge_wait.py` to watch and wait for background jobs.
- `bridge_playbook`, which returns `playbook.md`: how an orchestrator should use the bridge.
- Optional extras: `dev` (pytest) and `pdf` (pypdf, for PDF fetching in `web_fetch_mcp.py`).
- `config.example.json`; copy it to `config.json`. `config.json` and `worker_notes.md` stay local and are git-ignored.
- GitHub Actions workflow that runs the tests on Windows with Python 3.10 and 3.12.

Removed
- The local Ollama/OpenCode worker and its settings.

## 0.4.0 - 2026-11-21

- Initial public release.
