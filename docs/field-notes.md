# Field notes

These are the dated notes quoted in the README section "What running it taught me". I copied them word for word from `worker_notes.md` and `worker_notes-arsiv.md`, the notes files the bridge keeps (`add_worker_note` writes to the first one). Those two files are not part of the repository.

A note describes a worker on its date. Some behaviour has changed since, and the README says so where it matters. Entries are grouped by agent.

## codex

- 2026-12-09 As a review juror (gpt-6.2-sol, medium) on a 250-line diff plus a codebase leak hunt it gave 12 findings, 7 actionable, incl. a non-obvious quoted-newline record swallow the Sonnet juror missed; good juror. As a writer it takes rule wording literally (e.g. dropped an existing strip()): state what existing behaviour must stay.

Source: `worker_notes.md`, section `codex`.

## antigravity

- 2026-12-08 As a review juror (plan, gemini-4-hydrogen-high) on a 2.4k-line new-project diff it found 1 issue where the codex juror found 14 real ones, and called areas clean that were not; fine as a second juror, not as the only reviewer.

Source: `worker_notes.md`, section `antigravity`.

- 2026-11-18 A headless run returns SUCCESS with an empty answer when its turn stops at a tool call that needs approval (3 of 6 runs today; in the logs 7 of 11 "successful" runs were empty). Shell commands and MCP tools are refused headless; file edits in accept-edits work. Judge by files_changed.

Source: `worker_notes-arsiv.md`, section `antigravity`.

## claude

- 2026-12-08 from_review: when the note listed each writer's items, both sonnet writers fixed only those and never opened the attached reports. Since fix18 the brief puts the reports first; keep the note to scope decisions.

Source: `worker_notes.md`, section `claude`.

## general

- 2026-11-19 Tests written by the worker that wrote the code passed (86 of 86) while every real Codex run was reported as failed. After any change to the bridge run one real job per department.

Source: `worker_notes-arsiv.md`, section `general`.

- 2026-11-27 [routing] (backtest research, ~25 delegations): a fresh worker's own tests never caught the bugs that mattered. What did: a second worker told to write a brute-force reference from the spec BEFORE reading the code, and a cross-family review (Codex reviewing Claude-written modules and the reverse). Typical finds: selection on the future (dropping events with missing later bars), costs applied to h

Source: `worker_notes-arsiv.md`, section `general`.

- 2026-11-23 several check_agent_job calls sent in one message run one after another in the desktop app, not in parallel. 13 calls with wait_seconds=240 blocked for about 10 minutes with no output and the user interrupted. Wait on ONE job only (the slowest) and pass wait_seconds=0 for the rest; say in a line what is being waited for.

Source: `worker_notes-arsiv.md`, section `general`.

The 2026-11-27 entry ends mid-sentence in the archive itself.

## From the author's own working rules

The author's working rules for the orchestrator say to use departments before any Claude fan-out and to set a cheaper model on every sub-agent. The archive records the event behind that rule:

- 2026-11-18 A 10-agent Fable review plus one long main session used a whole Max 5-hour window in about 40 minutes (14% of the week, 25% of weekly Fable). Codex, Antigravity and the Pro worker reviewed the same files in 33-81 s at no cost to the Max account.

Source: `worker_notes-arsiv.md`, section `general`.
