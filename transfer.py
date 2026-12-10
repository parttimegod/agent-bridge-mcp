"""Cross-department continuation: briefs and auto-continue reasons (spec 6.11)."""
from __future__ import annotations

# The department is unusable until its window resets or the user logs in again.
QUOTA_ERRORS = frozenset({"QUOTA_EXHAUSTED", "COOLDOWN", "AUTH_REQUIRED"})
INFRA_ERRORS = frozenset({"EMPTY_OUTPUT", "WORKER_ERROR", "PERMISSION_DENIED"})

REVIEW_NOTE = (
    "The files above hold a review of your branch: its summary, if any, and the reviewers' reports "
    "with repros. Read the reports first. The note below, if any, holds scope decisions (it may skip "
    "findings or leave them to another branch); every other finding in files you own is yours. "
    "Reproduce each one first, fix it if it reproduces and breaks the spec, and add a test that "
    "fails before your fix. End your answer with the findings you skipped and why.")
REMAINING = "Finish the goal above. Keep the work already in the worktree; do not redo it."


def continuation_brief(original_brief: str, events: list[str], files_changed: list[str],
                       diff_stat: str, note: str = "", review_files: list[str] | None = None) -> str:
    parts = [original_brief.rstrip()]
    progress = []
    recent = list(events)[-15:]
    if recent:
        progress.append("\n".join(recent))
    if files_changed:
        progress.append("Changed files:\n" + "\n".join(f"- {p}" for p in files_changed))
    if diff_stat and diff_stat.strip():
        progress.append("```\n" + diff_stat.strip() + "\n```")
    if progress:
        parts.append("## Progress so far\n\n" + "\n\n".join(progress))
    parts.append("## Remaining work\n\n" + REMAINING)
    if review_files:
        parts.append("## Review findings\n\n" + "\n".join(f"- {p}" for p in review_files)
                     + "\n\n" + REVIEW_NOTE)
    if note:
        parts.append("## Note\n\n" + note)
    return "\n\n".join(parts) + "\n"


def _error(record: dict) -> str | None:
    summary = record.get("result_summary")
    if not isinstance(summary, dict):
        summary = record.get("result")
    if not isinstance(summary, dict):
        return None
    return summary.get("error")


def auto_continue_reason(record: dict, earlier: list[dict]) -> str | None:
    error = _error(record)
    if error in QUOTA_ERRORS:
        return "quota"
    if error in INFRA_ERRORS and earlier and _error(earlier[-1]) in INFRA_ERRORS:
        return "infra"
    return None
