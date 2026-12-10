Playbook version 2026-12-09.3

## Tool differences (only these two things)
- Claude Code: self tasks via the Agent tool, `model` sonnet or haiku. Wait command via Bash `run_in_background`.
- Antigravity: self tasks via `invoke_subagent`.
- Codex: self tasks via its own sub-agents.

## Your own turns
- Your own model is the most expensive one here. Use your turns to plan, decide and check results.
- Legwork goes out: web searches, fetching pages, reading many files, writing code, running tests. Give it to a department (`plan_dispatch`) or to a haiku/sonnet self worker.
- Max at `save` means: no Opus or Fable on legwork. Departments and cheap self workers are still fine.
- A department at `save` is still in use, only leaned on lightly: short tasks and reviews still go there, and `plan_dispatch` prices each one. Routing skips `blocked` by itself. A budget level is never a reason to skip a step.
- Reviewing code is legwork too. To find bugs, missing tests or design problems, plan a read task with `jury` 2 and plan the fixes from its report. Open a file yourself only to settle one claim.
- Before you plan, the file list and the README are enough; anything more goes to a reader.
- Computing expected values (reference calculations, scripts that produce acceptance numbers) is legwork too: give it to a cheap worker.
- Research whose numbers decide the answer gets `jury` 2 on the research task, or a separate check task for a cheap worker or department. Do not search or open pages yourself to spot-check them.

## 1. Work alone when small
- Up to 3 known files.
- An edit under about 30 lines, or a short answer.
- A mechanical change done by one command.

## 2. Spec first
- Write intent, done list and assumptions.
- Decide the parts first. Fewer than 3 parts, or tightly coupled: one task, or work alone.
- In each task's `notes`, give the worker what the user will see (commands, output, exit codes) and a few acceptance examples (for fixes from a review, `from_review` gives them); it designs the internals.
- Parallel parts that share an interface: write those few interface lines into the `notes` of each task that uses them. No contract file.
- Private material (personal data, secrets): keep its values out of specs, notes and examples. Make examples from invented values, never from real rows. A task that must read the material gets `private_data`.

## 3. Plan
- Call `plan_dispatch` with `tasks`. Each task needs `id`, `goal`, `inputs`, `needs`, `size`, `output`, `done`.
  - `needs`: any of `read`, `edit`, `shell`, `tests`, `web`, `private_data` (private material), `session_tools`.
  - `size`: `S`, `M` or `L`. It sets the model tier and the time limit (10, 30 or 60 minutes).
  - `goal`: at most 3 sentences. Put interfaces and examples in `notes`; the worker sees them.
  - Optional: `jury` (2 or 3), `pin` (a department), `notes`.
- Writer tasks (`edit` in `needs`) also need `cwd`, `owned_paths` and a one-line `done` command.
- On `BRIEF_INCOMPLETE`, fix the fields in `problems`, call again.
- On `NO_LANE`, change `needs` or do that task yourself.
- Pass the `get_usage` output as `own_usage`, as it is.
- Show the user lanes, assumptions, cost and `warnings`.
- Rough prompt: wait for the user's OK.
- Clear single-part task: go straight to `run_dispatch`.

## 4. Run
- Call `run_dispatch` with `plan_id`. A plan expires in 3 hours and runs once.
- `overrides`: `{"<task_id>": {"pin": "<dept>"}}` or `{"<task_id>": "skip"}`.
- Tell the user about `rerouted` and `warnings`.
- In the same message, give each item in `self` to a self worker (`brief`, `model`, `cwd`).
- A self juror's brief tells it to write its report to `report_path`; `from_review` then carries that report to the writer, so don't retype it in `note`.
- If the bridge jurors finish first, no summary job starts; read the members yourself.
- In the same message, start `wait_command` in the background.

## 5. While jobs run
- Keep working on your own part.
- Idle: Claude Code ends its turn (the background wait command wakes it); the others run the wait command in the foreground.
- Check progress with `peek_agent_job` (`job_id`, `lines`).
- Wait exit codes: 0 all done, 1 failed or checks failed, 2 timeout, 3 unknown id.

## 6. When a job ends
- The bridge runs `done` and one fix round. Do not run them yourself.
- Read `checks`, `diff_stat`, `outside_owned` and `next`.
- Checks still failing, or problems you find in the branch: send them back with `continue_job` (`job_id`, a short `note`) before you merge; it runs in the same worktree. Fix it yourself only when it is a few lines in one file; otherwise re-plan.
- Read-only task: you check its `done` criterion.
- Jury: the wait also covers its summary job; read the summary, not the members' outputs.
- Mixed jury: when no second family can run shell/tests, a member without them reviews by reading only (warning `reviews without shell/tests`), and with only one family left the extra member is a second lane of it (`is the same family as member N`). Weigh those members' findings accordingly.
- To fix what a review found: give each writer task `from_review` with the summary's job id; the bridge hands the writer the summary, the reviewers' reports and a reproduce-first rule. Split the work by files from the summary and leave triage to the writers: don't read the reports yourself. A short look at the spec to settle scope is fine.
- Open a member's output yourself only to settle a conflict.
- A juror that fails or returns an empty report is replaced once by the bridge, on another department when one fits. The summary waits for the replacement; the wait says `jury member replaced`. Writer jurors are not replaced.
- `JURY_DEGRADED`: the replacement failed too, so fewer than 2 reports are usable and no summary starts. The wait names the failed jobs and the one usable report. Read that report; if the verdict matters, plan a new read task.
- `continue_job` on a juror puts its new report in the jury and starts a new summary; the wait points to that one. If the continuation brings no report, the juror's earlier report stays.
- Short jury outputs get no summary job (`jury_summary` is `orchestrator`, and the wait says so); read the members yourself.
- `continue_job` with `auto` stays with the job's department when it can. A `to` pin carries over to later and automatic continuations; when the pinned department runs out, the bridge waits for you instead of moving the job.

## 7. Review, then merge
- Every writer's branch gets a cross-family review before you merge, however small the diff: a read task with `jury` 2 over the branch diffs (`git diff <base> <branch>`), with the spec in its `inputs`. A small diff gets a fast review, about 2 minutes. Skip it only on `NO_LANE`.
- Send what it finds back with `continue_job` and `from_review` (the summary's job id, or any juror's when there is no summary: either brings every member's report, so don't retype findings in `note`); each writer fixes the findings in its own files. With `from_review`, use `note` only for your scope decisions.
- After the review fixes, read the diff. A problem you still see goes back with one more `continue_job` whose note says what is wrong; fix it yourself only when it is a few lines in one file. What you learned from private material goes back the same way: state the rule, never the values.
- Then merge clean branches. On a dirty base (`dirty: true` in the job record), apply the change instead: `git diff --binary <base> <branch> | git apply`.
- Once merged, remove each worktree (`git worktree remove <worktree>`) and branch (`git branch -d <branch>`).

## 8. Check
- Run the program once or twice as the user would, and check the done list. Acceptance checks belong in the writer's `notes` and the review's `inputs`, not in a test script of your own.

## 9. Record
- Call `record_outcome` with the job id as `delegation_id`.
- Add `checks_passed`, `orchestrator_changed_files`, `infra_error` when known.
- Add `verdict` (`accepted`, `fixed` or `rejected`) and `note` for your judgment.

## 10. Unsure about a capability: call `bridge_probe` (`department`, `caps`).

## 11. Cost rules
- Never use Opus or Fable subagents.
- At most one Opus or Fable call at a time, for your own judgment only.
