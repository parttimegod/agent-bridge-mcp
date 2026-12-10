"""Jury groups: collect member outputs and build the summary task (spec 6.10).

Group shape (plain dict, stored in the plan):
    {"group_id": str, "plan_id": str, "task_id": str, "goal": str, "cwd": str,
     "members": [{"member": int, "job_id": str, "department": str}]}

Self members have an empty job id and write their report directly to the inputs folder.
A bridge member that failed once carries "failed": [{"job_id", "error"}] after the bridge replaced it.
"""
from __future__ import annotations

from pathlib import Path

import jobstore

SUMMARY_THRESHOLD_CHARS = 8000
SUMMARY_OUTPUT = ("Markdown with exactly these sections: Shared findings; Divergences (claim, then who said what); "
                  "Found by one member only; Confidence (high/medium/low, one line why).")
TERMINAL = jobstore.TERMINAL | {"lost"}
SELF_REPORT_MISSING = "self report missing"
DEGRADED = "JURY_DEGRADED"
MIN_USABLE = 2
_SMALL_LIMIT = 30000


def group_id(plan_id: str, task_id: str) -> str:
    return f"{plan_id}-{task_id}-jury"


def self_report_path(data_dir: Path, group: str, member: int) -> Path:
    return jobstore.job_dir(data_dir, group).resolve() / "inputs" / f"{member}-self.md"


def read_self_report(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text if text.strip() else ""


def member_output_paths(inputs: Path) -> list[Path]:
    return sorted(path for path in inputs.glob("*.md") if path.is_file()
                  and (not path.name.endswith("-self.md") or read_self_report(path)))


def _member_text(status: str, result: dict | None) -> str:
    result = result or {}
    if status == "done" and result.get("ok", True):
        return str(result.get("output") or "")
    why = str(result.get("error") or result.get("error_code") or "no details")
    return f"Member {status}: {why}"


def member_error(status: str, result: dict | None) -> str:
    """Why a bridge member has no usable report: its error and a short detail."""
    result = result or {}
    if status == "done" and result.get("ok", True):
        return "EMPTY_OUTPUT: the member returned an empty report"
    error = str(result.get("error") or result.get("error_code") or status)
    detail = " ".join(str(result.get("detail") or "").split())
    return f"{error}: {detail[:200]}" if detail else error


def usable_result(result: dict | None) -> bool:
    """A finished member result that holds a report."""
    result = result or {}
    return bool(result.get("ok")) and bool(str(result.get("output") or "").strip()
                                           or result.get("output_file"))


def collect(data_dir: Path, group: dict, *, finishing: dict | None = None) -> dict:
    """Collect bridge reports, including a finalizing member, and leave self reports in place."""
    states = []
    for m in group["members"]:
        job_id = m["job_id"]
        if not job_id:
            continue
        if finishing and finishing["job_id"] == job_id:
            record = finishing
            result = finishing["result"]
            status = "done" if result.get("ok") else "failed"
            if result.get("error") == "CANCELLED":
                status = "cancelled"
        else:
            record = jobstore.read_job(data_dir, job_id)
            status = jobstore.effective_status(record) if record else "lost"
            result = jobstore.read_result(data_dir, job_id) if status in TERMINAL else None
        if status not in TERMINAL:
            return {"done": False, "members": [], "total_chars": 0}
        # The slot's file is named after the department that wrote the current report.
        department = str((record or {}).get("agent") or m["department"])
        states.append(({**m, "department": department}, status, result))
    if not states:
        return {"done": False, "members": [], "total_chars": 0}
    inputs = jobstore.job_dir(data_dir, group["group_id"]) / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    members, total = [], 0
    for m, status, result in states:
        text = _member_text(status, result)
        if status == "done" and result and result.get("output_file"):
            full = data_dir / "outputs" / f"{m['job_id']}.txt"
            try:
                text = full.read_text(encoding="utf-8")
            except OSError:
                pass
        path = inputs / f"{m['member']}-{m['department']}.md"
        # A replacement or continuation on another department leaves no stale report in this slot.
        for old in inputs.glob(f"{m['member']}-*.md"):
            if old != path and not old.name.endswith("-self.md"):
                try:
                    old.unlink()
                except OSError:
                    pass
        path.write_text(text, encoding="utf-8")
        usable = status == "done" and bool(text.strip()) and (result or {}).get("ok", True)
        members.append({"member": m["member"], "department": m["department"], "status": status,
                        "path": str(path), "chars": len(text), "job_id": m["job_id"],
                        "usable": bool(usable), "error": "" if usable else member_error(status, result)})
        total += len(text)
    return {"done": True, "members": members, "total_chars": total}


def summary_task(group: dict, inputs_dir: Path) -> dict:
    files = member_output_paths(inputs_dir)
    total = sum(len(f.read_text(encoding="utf-8", errors="replace")) for f in files)
    return {
        "id": f"{group['task_id']}-summary"[:40],
        "goal": f"Summarize the jury members' answers to: {group.get('goal', '')}".strip(),
        "inputs": [str(f) for f in files],
        "needs": ["read"],
        "size": "S" if total <= _SMALL_LIMIT else "M",
        "output": SUMMARY_OUTPUT,
        "done": "every section present",
        "cwd": group.get("cwd", ""),
    }
