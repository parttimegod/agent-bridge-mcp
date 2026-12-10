# agent-bridge-mcp 0.5.0 reference

This page is the complete reference for version 0.5.0. The short introduction is in [README.md](../README.md). The orchestrator's working rule is `playbook.md`, which the `bridge_playbook` tool returns.

## Tools

| Tool | Purpose | Parameters |
|---|---|---|
| `plan_dispatch` | Validate task briefs, plan lanes, cost and worktrees | `tasks`, `urgent`, `orchestrator`, `own_usage` |
| `run_dispatch` | Re-route a saved plan and start its jobs | `plan_id`, `overrides`, `own_usage` |
| `continue_job` | Continue a finished dispatch job in the same workspace | `job_id`, `to`, `note`, `from_review` |
| `bridge_probe` | Test department capabilities in temporary folders | `department`, `caps` |
| `bridge_playbook` | Return `playbook.md` and its version line | none |
| `delegate_codex` | Run a Codex CLI task | `prompt`, `cwd`, `model`, `sandbox`, `reasoning_effort`, `approve_for_me`, `timeout_seconds`, `mcp_servers`, `prompt_file`, `team` |
| `delegate_claude` | Run a task on the Claude worker account (`claude -p`) | `prompt`, `cwd`, `model`, `permission_mode`, `effort`, `timeout_seconds`, `resume_session_id`, `max_budget_usd`, `allowed_commands`, `prompt_file` |
| `delegate_antigravity` | Run an Antigravity (`agy`) task | `prompt`, `cwd`, `model`, `mode`, `effort`, `timeout_seconds`, `resume_session_id`, `prompt_file`, `team` |
| `run_parallel_agents` | Run tasks concurrently | `tasks`, `max_concurrency`, `timeout_seconds` |
| `start_agent_job` | Start a background job | `agent`, `prompt`, `cwd`, `model`, `mode`, `sandbox`, `effort`, `timeout_seconds`, `resume_session_id`, `prompt_file`, `team` |
| `check_agent_job` | Query a job, optionally waiting | `job_id`, `wait_seconds`, `full` |
| `peek_agent_job` | Read a job's latest messages, tool calls and errors | `job_id`, `lines` |
| `cancel_agent_job` | Stop a job and its process | `job_id` |
| `list_agent_jobs` | List background jobs | `all_processes` |
| `bridge_budget` | 5-hour and weekly usage limits per department | `own_usage`, `refresh` |
| `bridge_status` | Workers, cooldowns, budget levels and notes | `verbose` |
| `bridge_stats` | Summary of the delegation log | `days` |
| `record_outcome` | Record a verdict and objective check fields | `delegation_id`, `verdict`, `note`, `checks_passed`, `orchestrator_changed_files`, `infra_error` |
| `set_cooldown` | Set or clear a cooldown (`all` clears every key) | `key`, `minutes`, `reason` |
| `add_worker_note` | Add a dated note to `worker_notes.md` | `agent`, `note` |

Defaults worth knowing: `timeout_seconds` is 300 for the `delegate_*` tools, 360 for `run_parallel_agents` and 600 for `start_agent_job`. `bridge_stats` reads 14 days unless `days` is given. `max_concurrency` is 4.

## Dispatch

### Two steps

`plan_dispatch` validates every brief and saves a plan that expires after 3 hours and can run once. `run_dispatch` re-checks quota and starts the bridge jobs in the background. `overrides` is JSON text that maps a task id to `"skip"` or `{"pin": "<department>"}`. A pin is only a routing preference.

A brief has these fields:

| Field | Meaning |
|---|---|
| `id` | 1 to 40 characters from `A-Za-z0-9_-` |
| `goal` | what to do; above 3 sentences or 600 characters the plan carries a warning to split it or move detail to `notes` |
| `inputs` | files or text the worker needs |
| `needs` | any of `read`, `edit`, `shell`, `tests`, `web`, `session_tools`, `private_data` |
| `size` | `S`, `M` or `L`; sets the model tier and the time limit (`S` 600, `M` 1800, `L` 3600 seconds) |
| `output` | what the worker must hand back |
| `done` | the acceptance criterion; for a writer, a one-line command |
| `cwd`, `owned_paths` | required for writers (`edit` in `needs`) |
| `pin`, `jury`, `notes`, `from_review`, `contract` | optional |

Missing or wrong fields give `BRIEF_INCOMPLETE` with the list in `problems`. A brief no department can serve gives `NO_LANE`.

### Routing and the `self` lane

`departments.json` lists each department's modes, capabilities (`read`, `edit`, `shell`, `tests`, `web`, `session_tools`, `private_data`), the `S`/`M`/`L` model and effort tiers, the `self` definitions and a starting cost table. Routing uses capabilities verified by `bridge_probe`, live quota and cost. `urgent=true` favours the faster speed class. The bridge does not run `self` jobs. It returns the brief to the orchestrator (`claude-code`, `antigravity` or `codex`), together with a `wait_command` for the bridge jobs. `wait_command` runs `bridge_wait.py` with `--all` (see below), and adds `--data-dir` when the state folder is not the default. `run_dispatch` returns job ids and that command at once; results are in the job records when the jobs end.

### Worktrees and checks

Each parallel writer gets a git worktree under `data/worktrees/` and a branch `task/<plan_id>-<task_id>`. In a folder without git the bridge runs `git init`, adds a `.gitignore` and makes a first commit. A dirty working tree is snapshotted, and the result can be applied as a patch: `git diff --binary <base> <branch> | git apply`. If the repository is too large for a worktree, a bridge writer runs in the original checkout, one after another (warning `REPO_TOO_LARGE`), and a `self` writer is refused.

For a bridge job, the bridge runs the `done` command when the job ends (through `pwsh` or `powershell` on Windows). If it fails, one fix round goes to the same department (`fix_job_id`). The job record then holds `checks`, `diff_stat` (the diff summary) and `outside_owned` (files changed outside `owned_paths`). A `self` task is not run by the bridge: its brief goes to the orchestrator, which runs the `done` check itself.

### Cooldown and blocked departments

A direct call (`delegate_*`, `start_agent_job`, `run_parallel_agents`) to a department in cooldown or at budget level `blocked` fails with `COOLDOWN` before any process starts. Planned dispatch does not fail on it: routing skips blocked and cooling departments, and the plan gets `NO_LANE` for a task that no remaining lane can take.

### Secrets guard

`secrets_guard.py` scans each task's `goal`, `inputs`, `notes`, `output`, `done`, `cwd` and `owned_paths`, the first 256 KB of each input file and the real `.env` and `.env.<name>` files at the top of `cwd` (not `.env.example`, `.sample` or `.template`). It looks for secret-like strings (`sk-ant-`, `sk-`, `ghp_`, `github_pat_`, `AKIA`, `AIza`, `xox?-`, a `PRIVATE KEY` block), home-folder paths such as `.claude*`, `.codex`, `.gemini`, `.ssh`, `.aws`, `.netrc` and `.git-credentials`, and file names such as `*.pem`, `id_rsa*`, `id_ed25519*`, `credentials*.json` and `oauth_creds.json`. A hit adds `private_data` to the task and the warning `PRIVATE_DATA_ADDED: <task>: <reason>`. Direct calls to Codex or Antigravity (`start_agent_job`, `delegate_*`, `run_parallel_agents`) and `continue_job` notes to those agents are refused with `PRIVATE_DATA` when they match; the same request may go to Claude.

Claude runs always get `--disallowedTools` rules that forbid `Read` and `Edit` on `~/.claude*/.credentials.json`, `~/.codex/auth.json`, `~/.gemini/oauth_creds.json` and `~/.ssh/**`. Bash cannot be filtered by path, so this is not a sandbox. Codex `workspace-write` jobs from dispatch start with `-c sandbox_workspace_write.network_access=false` unless the task needs `web`. An Antigravity `plan` run that changes files gives `UNEXPECTED_FILE_CHANGES` and names the first 5 paths; only writers and Antigravity runs are checked this way.

### Jury

`jury: 2` or `3` sends the same brief to different model families. Member outputs go to `data/jobs/<group>/inputs/`. When the members' reports together are over 8000 characters, a summary job (`jury_summary_job_id`) starts on the cheapest suitable lane. A `self` member writes its report to a file; its text counts toward the 8000 characters once it exists. While a `self` report is missing, no summary starts and the record says `self report missing`; short reports get no summary job (`jury_summary` is `orchestrator`). A member that fails or returns an empty report is restarted once on another department (`jury_replaced_by`). If that also fails and fewer than 2 reports are usable, no summary starts and the record carries `jury_summary: "degraded"` and `JURY_DEGRADED`. Writer members are not restarted. `continue_job` on a member replaces its report and restarts the summary; if the continuation brings no report, the old one stays (`JURY_MEMBER_KEPT`).

### Continuing

`continue_job` resumes a finished dispatch job with a progress summary, in the same worktree. `to` is `auto` or a department; a pin carries over to later continuations. `from_review` takes the job id of a review (the summary's, or any juror's) and hands the writer the summary and all reports with a reproduce-first rule; `note` is then for scope decisions only. With `auto_continue` set to `auto`, the bridge continues on its own after a quota, cooldown or authorization error, or after two infrastructure errors in a row (at most two automatic continuations per chain, the failing department left out). With `ask` it does not. A pinned department that has run out gives `AUTO_CONTINUE_SKIPPED`.

If `agy` exits without a result event, the bridge resumes the same conversation once (`RESUMED:` warning). When it cannot, for a quota error or because less than 30 seconds remain, `RESUME_SKIPPED:` says why. For Antigravity, `quota_before` is read from the quota group of the job's model.

## Modes and `team=true`

- **codex (`sandbox`)**: `read-only` (default) and `workspace-write`. `danger-full-access` is a valid sandbox value but is not in the default `allowed_modes`; add it there to use it.
- **claude (`permission_mode`)**: `read` (default; `dontAsk` with `Read,Grep,Glob`; `WebSearch` and `WebFetch` on unless `claude_web_tools` is `false`; `Bash` is offered, but only commands from `allowed_commands` run), `edit` (`acceptEdits`; edits files and runs no commands except the prefixes in `allowed_commands`, which apply in every mode), `auto` (runs commands that pass Claude Code's safety classifier), `manual`, `dontAsk`, `bypassPermissions` (not in the default `allowed_modes`). Aliases: `plan` is `read`, `acceptEdits` is `edit`, `default` is `manual`. With the default `claude_output_format` (`stream-json`), a run cut off before its last `result` event returns the streamed text with a `PARTIAL_OUTPUT` warning.
- **antigravity (`mode`)**: `plan` (default, read-only), `accept-edits` (can write), `auto` (not in the default `allowed_modes`). Headless `agy` cannot ask for approval and ends the turn at the first call that needs it. The bridge therefore passes permission rules to every run. Reads are allowed on all drives (writes follow the mode). Shell commands and MCP tools are denied by rule, so the model sees the refusal and goes on. The exception is the web-fetch MCP server (`antigravity_web_fetch_server`, default `web-fetch`). The `agent-bridge` server and all others stay off. The folders `~/.claude*`, `~/.codex`, `~/.gemini`, `~/.ssh` and the `.env` in the working folder are closed. If a call without approval still cuts the turn, the bridge resumes the conversation once (`antigravity_resume_on_refusal`); without a reply the result is `PERMISSION_DENIED`. A timeout returns the text so far with `PARTIAL_OUTPUT`. A `.serena` folder created during a run is removed at its end, unless it existed before.
- **`team=true`**: only `codex` and `antigravity` (other agents give `INVALID_ARGUMENT`). Codex uses `gpt-6.2-astra` as lead and `gpt-6.2-sol` for sub-agents. Antigravity uses `gemini-4-argon-high` and `gemini-4-hydrogen-high`. `model` replaces the lead. For Antigravity the bridge reads `agy models` (cached for an hour in `data/agy_models.json`) and picks the next tier when a configured model is not offered; a label such as `Gemini 4 Neon (High)` is accepted as a model id. Sub-agents multiply token use, so use `team=true` only for work that splits into independent parts.
- **`allowed_commands`**: `delegate_claude` takes comma-separated command prefixes such as `dotnet test,git diff`.
- **`prompt_file`**: an absolute path to a file of at most 200000 bytes. Its text is appended to the prompt.

## Background jobs and `bridge_wait.py`

`start_agent_job` starts a job. `check_agent_job`, `peek_agent_job`, `cancel_agent_job` and `list_agent_jobs` manage it. Each job keeps `job.json`, `result.json`, `events.log`, `stderr.log` and `brief.md` in `data/jobs/<id>/`. If the bridge process that started a job is gone, its status is `lost`.

`bridge_wait.py` waits for jobs from a separate process:

```
python bridge_wait.py JOB_ID [JOB_ID ...] [--any|--all] [--timeout S] [--interval S] [--data-dir D]
```

`--timeout` defaults to 3600 and `--interval` to 5. Exit codes: `0` success (with `--all`, every job finished; with `--any`, at least one has finished and the others may still be running), `1` failed, cancelled, lost or checks failed, `2` timeout, `3` unknown id.

## Results and error classes

| Field | Meaning |
|---|---|
| `ok` | success flag |
| `error` | error class or `null` |
| `output` | the worker's answer; above `max_output_chars` it is cut and the full text goes to `output_file` |
| `files_changed` | changed files, for writers and Antigravity `plan` runs |
| `warnings` | permission denials, no file changes, cut tool output, `PARTIAL_OUTPUT` and similar |
| `meta` | `num_turns`, `status`, `effort`, `profile`, `team`, `subagent_calls`, `resumed` |
| `usage` | `input`, `output`, `cache_read`, `cache_write`, `cost_usd` |
| `id` | 10-character delegation id, the same as `job_id` |

Error classes:

- Validation and locks: `EMPTY_PROMPT`, `PROMPT_FILE_INVALID`, `UNKNOWN_AGENT`, `UNKNOWN_DEPARTMENT`, `INVALID_TASK`, `INVALID_ARGUMENT`, `INVALID_CAPS`, `INVALID_OVERRIDES`, `INVALID_ORCHESTRATOR`, `RECURSION_LIMIT_REACHED`, `INVALID_CWD`, `CWD_REQUIRED`, `CWD_NOT_ALLOWED`, `CWD_BUSY`, `LOCK_UNAVAILABLE`, `INVALID_MODE`, `MODE_NOT_ALLOWED`, `PRIVATE_DATA`.
- Dispatch and continuing: `BRIEF_INCOMPLETE`, `DUPLICATE_TASK_ID`, `NO_LANE`, `PLAN_NOT_FOUND`, `PLAN_EXPIRED`, `PLAN_ALREADY_RUN`, `GIT_PROBE_FAILED`, `WORKTREE_FAILED`, `START_JOB_FAILED`, `DISPATCH_FAILED`, `DISPATCH_FINALIZE_FAILED`, `DISPATCH_STATE_ERROR`, `NOT_DISPATCH_JOB`, `JOB_ALREADY_CONTINUED`, `JOB_RUNNING`, `CONTINUATION_TASK_UNAVAILABLE`, `CONTINUATION_STATE_ERROR`, `AUTO_CONTINUE_SKIPPED`.
- Worker and runtime: `WORKER_PROFILE_MISSING`, `BINARY_NOT_FOUND`, `SPAWN_FAILED`, `TIMEOUT`, `CANCELLED`, `COOLDOWN`, `AUTH_REQUIRED`, `QUOTA_EXHAUSTED`, `BUDGET_EXHAUSTED`, `MAX_TURNS`, `EMPTY_OUTPUT`, `PERMISSION_DENIED`, `INVALID_MODEL`, `WORKER_ERROR`, `INTERNAL_ERROR`.
- State and records: `STATE_WRITE_FAILED`, `INVALID_VERDICT`, `OUTCOME_REQUIRED`, `UNKNOWN_JOB_ID`.

## `config.json` settings

The server reads `config.json` from its own folder, or from the path in `AGENT_BRIDGE_CONFIG_PATH`. Copy `config.example.json` to start. The first table shows the values in `config.example.json`. The second lists keys that are not in the example and the fallback the code uses when they are missing.

| Key | Example value | Meaning |
|---|---|---|
| `worker_notes_file` | `"worker_notes.md"` | file for worker notes |
| `claude_output_format` | `"stream-json"` | `stream-json` or `json` |
| `auto_continue` | `"auto"` | `auto` or `ask` |
| `claude_config_dir` | `"~/.claude-worker"` | profile folder of the Claude worker account; empty means the orchestrator's own account |
| `codex_default_effort` | `"medium"` | default `model_reasoning_effort` |
| `codex_default_model` | `"gpt-6.2-sol"` | model for single Codex runs |
| `codex_worker_mcp` | `"none"` | `none` or `all`; `all` keeps the other servers but still excludes `agent-bridge` |
| `codex_extra_config` | `["features.network_proxy=false"]` | extra `-c` settings for Codex |
| `codex_team_model`, `codex_team_worker_model` | `gpt-6.2-astra`, `gpt-6.2-sol` | lead and sub-agent for Codex `team=true` |
| `antigravity_models` | `gemini-4-hydrogen-high`, `gemini-4-argon-high`, `gemini-4-neon-high` | ordered list; the first one not in cooldown is used |
| `antigravity_team_model`, `antigravity_team_worker_model` | `gemini-4-argon-high`, `gemini-4-hydrogen-high` | lead and sub-agent for Antigravity `team=true` |
| `antigravity_tiers` | `top` argon, `strong` neon, `standard` hydrogen (all `-high`) | model per tier |
| `antigravity_groups` | `argon` to `argon`, `hydrogen`, `neon` and `flash` to `gemini`, `claude` and `gpt` to `third_party` | maps model names to quota groups |
| `allowed_modes` | codex: `read-only`, `workspace-write`; claude: `read`, `edit`, `auto`, `manual`, `dontAsk`; antigravity: `plan`, `accept-edits` | allowed modes per agent |
| `max_parallel` | claude 1, codex 2, antigravity 2 | in-process concurrency |
| `max_output_chars` | `16000` | truncation threshold |
| `budget` | `blocked_left`, `spend_*`, `save_*`, `pace_floor` | quota thresholds |

Keys that are not in the example (code fallback in parentheses):

| Key | Meaning |
|---|---|
| `claude_allow_orchestrator_account` (`false`) | allow Claude delegation with the orchestrator's account when `claude_config_dir` is empty; otherwise `WORKER_PROFILE_MISSING` |
| `claude_tools` (`Read,Grep,Glob,Bash` for read, `Read,Grep,Glob,Bash,Edit,Write` for write) | `--tools` values |
| `claude_setting_sources` (`"user"`) | value for `--setting-sources` |
| `claude_max_budget_usd` (`0`) | cap used when the call passes `0`; `0` means none |
| `claude_web_tools` (`true`) | pre-allow `WebSearch` and `WebFetch` |
| `antigravity_web_fetch_server` (`"web-fetch"`) | MCP server allowed for Antigravity runs |
| `antigravity_resume_on_refusal` (`1`) | resumes a turn cut by a missing approval |
| `antigravity_private_paths` (none) | extra closed paths |
| `cooldown_minutes` (map of `quota`, `auth`) | fallback cooldown when no reset time is parsed |
| `strip_env_prefixes` (`CLAUDE`, `ANTHROPIC`, `USE_LOCAL_OAUTH`, `USE_STAGING_OAUTH`) | environment prefixes removed for workers |
| `data_dir` (`data` beside `server.py`) | state folder |

## Environment variables

| Name | Meaning |
|---|---|
| `AGENT_BRIDGE_CONFIG_PATH` | path to `config.json` |
| `AGENT_BRIDGE_DATA_DIR` | state folder (before `data_dir`) |
| `AGENT_BRIDGE_CLAUDE_CONFIG_DIR` | Claude worker profile folder (before `claude_config_dir`) |
| `AGENT_BRIDGE_MAX_DEPTH` | allowed delegation depth, default `1` |
| `AGENT_BRIDGE_DEPTH` | current depth, default `0` |
| `AI_CODING_ROOT` | fallback working directory when the current one is unavailable; defaults to the server folder |
| `CLAUDE_BIN`, `CODEX_BIN`, `AGY_BIN` | explicit path to each CLI |
| `CODEX_HOME` | folder with Codex's `config.toml` (default `~/.codex`) |
| `CLAUDE_CODE_GIT_BASH_PATH` | kept in the Claude worker environment |
| `CLAUDE_CODE_ACCOUNT_UUID` | compared with the worker profile to warn when it is the orchestrator's account |
| `APPDATA`, `LOCALAPPDATA` | used to find the npm Codex and `agy.exe` on Windows |

## State files and cooldown

State lives in `AGENT_BRIDGE_DATA_DIR`, else `data_dir`, else `data/` next to `server.py`: `delegations.jsonl` (moved to `archive/` at the first 0.5.0 start; rotates to `delegations.1.jsonl` at 5 MB), `cooldowns.json`, `budget_state.json`, `quota_history.jsonl`, `own_usage.json`, `capabilities_verified.json`, `costs.json`, `plans/`, `worktrees/`, `jobs/<id>/` (kept 7 days), `locks/`, `agy_models.json`, `serena/` (markers for `.serena` cleanup) and `outputs/` (cut outputs, kept 14 days). Writer locks are lock files; a lock from a dead process or older than 6 hours is removed. `worker_notes.md` keeps notes under `## <agent>` headings. The snapshot that fills `files_changed` is taken only for writers and Antigravity runs, so a read-only Codex or Claude run that changes files is not reported. Antigravity may read its own `~/.gemini/antigravity-cli/brain` folder, where `agy` stores large tool output; the rest of `~/.gemini` is closed.

A quota or authorization failure records a cooldown until the parsed reset time, or for `cooldown_minutes`. A later successful run clears it. To clear one by hand call `set_cooldown("<key>", 0)`, or `set_cooldown("all", 0)`.

## Usage budget

`bridge_budget` reads 5-hour and weekly limits for `codex`, `antigravity`, `claude` (only with a separate profile) and `max` (when `own_usage` is given as JSON text). For each department it returns the level, the time it lasts until, a short reason and `order`, the most comfortable first. Levels:

- `spend`: weekly quota would otherwise go unused, so use it freely.
- `normal`.
- `unknown`: no data, or a snapshot older than 15 minutes; blocks nothing.
- `save`: lean on it lightly; delegation results get a `BUDGET:` warning.
- `blocked`: limit reached (2% or less left, or blocked by the provider); calls fail with `COOLDOWN` and no process starts. For Antigravity, a run can still start if another model group in the selection has room.

Cached readings are reused for 120 seconds unless `refresh` is set. Antigravity model choice (`antigravity_tiers`) follows quota. From the command line: `python budget.py` with `--json`, `--refresh` or `--own '<json>'`.

## Troubleshooting

1. `AUTH_REQUIRED` from the Claude worker: run `login-claude-worker.ps1`, log in with the worker account and check the account it reports, then call `set_cooldown("claude", 0)`. The script uses the same profile folder as the server: `AGENT_BRIDGE_CLAUDE_CONFIG_DIR`, then `claude_config_dir` from the config file named by `AGENT_BRIDGE_CONFIG_PATH` (default `config.json` beside the script), then `~/.claude-worker`.
2. The Codex Windows sandbox asks for UAC: keep `features.network_proxy=false` in `codex_extra_config`. With the proxy on, every switch between `read-only` and `workspace-write` triggers an elevated setup.
3. Changes to `server.py` do not show up: an MCP client loads the server when it starts it, so start a new session.
4. Tests: `pip install -e ".[dev]"`, then `python -m pytest -q`.

## Other files

- `web_fetch_mcp.py` is a small read-only MCP server (GET only, public addresses only) that opens a web page or PDF. Register it with the name `web-fetch` in Antigravity; the bridge allows it in Antigravity runs. PDF text needs the `pdf` extra (`pip install -e ".[pdf]"`, which installs `pypdf`).
- `tools/trial/` holds three helper scripts: `cost.py` (token and wall-time totals of a Claude Code session and its sub-agents), `timeline.py` (a compact timeline of a transcript) and `wait_event.py` (waits until a transcript gets a matching tool call). They are not part of the server.
