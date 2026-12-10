> This report describes version 0.4.0 of agent-bridge-mcp. The test names and the local Ollama backend it mentions belong to 0.4.0 and are not in 0.5.0. For 0.5.0, see the README.

# Field report: the first three days

**172 delegated runs on 19, 20 and 21 November 2026 (local time, UTC+3).** The counts come from the bridge's delegation log. The log itself is not published, because it records folder paths. Its aggregated counts are in [field-report-2026-11.stats.json](field-report-2026-11.stats.json). Where a sentence below explains a cause, it is my own observation from field notes, and I say so.

This bridge is new. I set up the first version on 15 November 2026, and the current log starts on the evening of 18 November. This page covers everything in that log up to the snapshot on 21 November at 15:21 UTC: three days in which orchestrating agent sessions on one PC handed 172 tasks to four backends. That is a short window, with one user. I publish it because the numbers are real, not because they are large.

## What ran

| Backend | Runs | Finished | Rate | Median time | Read-only / write-capable |
|---|---:|---:|---:|---:|---:|
| Antigravity | 80 | 63 | 79% | 3 min 42 s | 50 / 30 |
| Claude Code | 61 | 58 | 95% | 4 min 43 s | 15 / 46 |
| Codex CLI | 28 | 28 | 100% | 2 min 11 s | 25 / 3 |
| Local model (Ollama) | 3 | 3 | 100% | 10 s | 3 / 0 |
| **Total** | **172** | **152** | **88%** | | 93 / 79 |

"Finished" means the run ended without an error class. It does not mean the work was right (see lesson 1). Three of the finished runs returned no text. They were write-capable runs, which are judged by the files they changed and get a warning instead of an error. The runs add up to about 20.5 hours of worker time, and 157 of them ran as background jobs. Three more calls were refused before any process started: two for an invalid `prompt_file` and one because the backend was in cooldown.

## What failed

20 of the 172 runs failed.

| Error class | Runs | Backend |
|---|---:|---|
| `EMPTY_OUTPUT` | 9 | Antigravity |
| `QUOTA_EXHAUSTED` | 5 | Antigravity 4, Claude Code 1 |
| `WORKER_ERROR` (unclassified) | 4 | Antigravity |
| `TIMEOUT` | 2 | Claude Code |

## Three lessons

**1. A finished run is not a correct result.** The orchestrator can record a verdict after it checks a result: `accepted`, `fixed` or `rejected`. Only 16 of the 172 runs have one, and they lean toward problems, because that is when recording matters: 4 accepted, 6 fixed, 6 rejected. All 16 were finished runs. So at least 12 finished runs delivered work that could not be used as delivered.

This release is an example. The first round of the security hardening passed every test, including the ones its author had added. Four independent reviewer agents then ran the code and demonstrated gaps those tests had missed. Each gap is now pinned by a test in `tests/test_server.py`:

- `*` and `git:*` were accepted as allowed commands, and so was a NUL character (`test_allowed_commands_rejects_wildcards`, `test_allowed_commands_rejects_control_characters`).
- With the home folder or a drive root as working directory, `prompt_file` could read a credentials file (`test_prompt_file_cwd_home_is_not_a_root`, `test_prompt_file_cwd_drive_root_is_not_a_root`).
- The whole system temp folder was an allowed root (`test_prompt_file_temp_root_is_only_agent_bridge_subfolder`).
- The error message revealed whether a file outside the allowed folders existed (`test_prompt_file_outside_roots_error_does_not_reveal_existence`).
- Three configuration regressions: a config path that overrode an environment variable, a changed default home folder, and relative folders resolved against the process working directory (`test_opencode_env_override_beats_config`, `test_home_dir_falls_back_to_module_directory`, `test_relative_data_dir_is_resolved_against_project_dir`).

The rule I work by now: a worker's "done" is a claim, tests written by the same worker prove little, and a different model has to try to break the change.

**2. Most failures are one backend failing in one way.** Nine of the 20 failures are Antigravity ending a read-only run with no text, after a median of 18 seconds. From my field notes, the cause I could confirm is that in headless mode it denies shell commands and reads outside the project folder without asking, and then ends the run with nothing to show. The bridge reports this as `EMPTY_OUTPUT` instead of success. The fix is a note that the orchestrator reads before it delegates: pass the material through `prompt_file` and tell the worker to use no tools. Notes like this are why `add_worker_note` exists.

**3. Quota decides who gets the work.** Five runs died on an exhausted quota. The four Antigravity ones had already run for a median of 11 minutes. My field notes also record one evening of heavy use that emptied a provider's 5-hour limit. Each subscription has a 5-hour and a weekly limit, and they run out at different speeds. `bridge_budget` reads the limits of Codex, Antigravity and a separately profiled Claude Code without sending a prompt to a model, and ranks them `spend`, `normal`, `unknown`, `save` or `blocked`. A `blocked` backend is refused before a process starts, and a run that fails on quota sets a cooldown until the provider's reset time.

## What these numbers do not show

- Three days, one user, one Windows 11 PC. They say nothing about other setups.
- Verdicts exist for 16 of 172 runs. The real share of usable results is unknown.
- The log stores the length and a hash of each prompt, not its text, so task difficulty is not measured.
- Claude Code reported an API-equivalent cost of 74.41 USD for its 61 runs. They ran on a flat subscription, so this shows the size of the work, not a bill.
- Readers cannot recompute these counts, because the log is private. `bridge_stats` produces the same per-backend summary for anyone's own log.

## Where the numbers come from

`bridge_stats(days=30)` gives the per-backend runs, finished counts, error classes, medians, verdicts and cost. The read-only and write-capable split, the background-job count, the worker hours, the per-day counts and the error medians were aggregated from the same log file with a short script that outputs counts only.

Emirhan Bahçacı, 21 November 2026
