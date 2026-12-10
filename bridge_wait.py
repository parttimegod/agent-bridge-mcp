"""Wait for agent-bridge background jobs from a separate process (spec 6.9).

python bridge_wait.py JOB_ID [JOB_ID ...] [--any|--all] [--timeout S] [--interval S]
Exit codes: 0 all done, 1 failed/cancelled/lost/checks failed, 2 timeout, 3 unknown id.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import jobstore
import jury
import plans


def _summary(record: dict, result: dict | None) -> dict:
    merged = dict(result or {})
    merged.update(record.get("result_summary") or {})
    return merged


def _count(value):
    if isinstance(value, (list, tuple)):
        return len(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _checks_state(record: dict) -> str:
    checks = record.get("checks")
    if not isinstance(checks, dict) or "passed" not in checks:
        return "-"
    return "passed" if checks["passed"] else "failed"


def job_line(record: dict, result: dict | None) -> str:
    info = _summary(record, result)
    files = _count(info.get("files_changed"))
    chars = info.get("output_chars")
    if chars is None and isinstance(info.get("output"), str):
        chars = len(info["output"])
    error = info.get("error")
    line = (
        f"{record.get('job_id', '-')} {record.get('agent', '-')} "
        f"{jobstore.effective_status(record)} "
        f"error={error or '-'} "
        f"files={'-' if files is None else files} "
        f"output={'-' if chars is None else chars} "
        f"checks={_checks_state(record)} "
        f"branch={record.get('branch') or '-'}"
    )
    if record.get("fix_job_id"):
        line += f" fix={record['fix_job_id']}"
    return line


def _resolve(data_dir: Path, job_id: str):
    """Return (record_to_report, result, finished) following fix jobs."""
    record = jobstore.read_job(data_dir, job_id)
    if record is None:
        return None
    shown = record
    seen = {job_id}
    fix_id = jobstore.successor_id(record)
    while fix_id and fix_id not in seen:
        fix = jobstore.read_job(data_dir, fix_id)
        if fix is None:
            break
        seen.add(fix_id)
        # Report the fix job's final state under the original id.
        shown = {**record, "status": fix.get("status"),
                 "server_pid": fix.get("server_pid"),
                 "server_started": fix.get("server_started"),
                 "result_summary": fix.get("result_summary"),
                 "checks": fix.get("checks")}
        record_result = jobstore.read_result(data_dir, fix_id)
        if not jobstore.successor_id(fix):
            return shown, record_result, _finished(fix)
        fix_id = jobstore.successor_id(fix)
        record = {**record, **{k: fix.get(k) for k in ("status",)}}
    return shown, jobstore.read_result(data_dir, job_id), _finished(shown)


def _finished(record: dict) -> bool:
    return jobstore.effective_status(record) != "running" and \
        jobstore.effective_status(record) in (jobstore.TERMINAL | {"lost"})


def _ok(record: dict) -> bool:
    # A jury member the bridge replaced hands its outcome to the replacement, which is waited on too.
    return bool(record.get("_handed_off")) or (
        jobstore.effective_status(record) == "done" and _checks_state(record) != "failed")


def _settled(fields: dict) -> tuple[str | None, str]:
    if fields.get("jury_summary_job_id"):
        return fields["jury_summary_job_id"], ""
    if fields.get("jury_summary") == "orchestrator":
        return "orchestrator", fields.get("jury_summary_reason", "")
    if fields.get("jury_summary") == "degraded":
        return "degraded", fields.get("jury_summary_error", "")
    return None, ""


def _summary_state(data_dir: Path, record: dict) -> tuple[str | None, str]:
    """Return a summary job id, pending, orchestrator, degraded, or None, with any reason."""
    if not record.get("plan_id") or not record.get("task_id"):
        return None, ""
    try:
        plan = plans._read(data_dir, record["plan_id"])
    except Exception:
        plan = {}
    group = (plan.get("jury_groups") or {}).get(record["task_id"]) if isinstance(plan, dict) else None
    # The plan holds the summary of the newest member reports; a member's own fields can be older.
    fields = (plan.get("jury_summaries") or {}).get(record["task_id"]) if group else None
    if fields is not None:
        return _settled(fields)
    if record.get("jury_summary_job_id") or record.get("jury_summary"):
        return _settled(record)
    if not group:
        return None, ""
    try:
        for member in group.get("members") or []:
            if member.get("job_id"):
                other = jobstore.read_job(data_dir, member["job_id"])
                if other is not None and not _finished(other):
                    return "pending", ""
    except Exception:
        return None, ""
    return None, ""


def _print_next(reported: dict[str, dict]) -> None:
    for job_id, record in reported.items():
        if step := jobstore.next_step(record):
            print(f"next {job_id}: {step}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bridge_wait.py")
    parser.add_argument("job_ids", nargs="+")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--any", dest="any_", action="store_true")
    mode.add_argument("--all", dest="all_", action="store_true")
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir or os.environ.get("AGENT_BRIDGE_DATA_DIR")
                    or Path(__file__).resolve().parent / "data")
    ids = list(dict.fromkeys(args.job_ids))

    unknown = [i for i in ids if _safe_read(data_dir, i) is None]
    if unknown:
        for job_id in unknown:
            print(f"unknown: {job_id}", flush=True)
        return 3

    deadline = time.monotonic() + args.timeout
    reported: dict[str, dict] = {}
    pending = list(ids)
    jurors: dict[str, dict] = {}      # finished jurors whose summary is not settled yet
    told: set[str] = set()            # jury groups already reported as having no summary job
    summaries: list[str] = []         # summary jobs still being waited on
    while True:
        for job_id in list(pending):
            state = _resolve(data_dir, job_id)
            if state is None:
                continue
            record, result, finished = state
            if finished:
                print(job_line(record, result), flush=True)
                reported[job_id] = record
                pending.remove(job_id)
                successor = record.get("jury_replaced_by")
                if successor and _safe_read(data_dir, successor) is not None:
                    # The replacement's outcome and jury summary stand for this member's.
                    reported[job_id] = {**record, "_handed_off": True}
                    if successor not in reported and successor not in pending:
                        print(f"jury member replaced: {job_id} -> {successor}", flush=True)
                        pending.append(successor)
                elif record.get("plan_id") and record.get("task_id"):
                    jurors[job_id] = record
                if args.any_:
                    break
        for job_id, record in list(jurors.items()):
            state, reason = _summary_state(data_dir, record)
            if state == "pending":
                continue
            del jurors[job_id]
            if state == "degraded":
                group = f'{record.get("plan_id")}/{record.get("task_id")}'
                if group not in told:
                    told.add(group)
                    print(f'jury summary: none for {record.get("task_id")} ({reason or jury.DEGRADED})',
                          flush=True)
                continue
            if state == "orchestrator":
                group = f'{record.get("plan_id")}/{record.get("task_id")}'
                if group not in told:
                    told.add(group)
                    detail = ("self report missing when the bridge jurors finished"
                              if reason == jury.SELF_REPORT_MISSING else "short outputs")
                    print(f'jury summary: none for {record.get("task_id")} '
                          f"({detail}); read the members yourself", flush=True)
                continue
            if state and state not in reported and state not in summaries:
                print(f"jury summary: read {state}", flush=True)
                summaries.append(state)
        for job_id in list(summaries):
            state = _resolve(data_dir, job_id)
            if state is not None and state[2]:
                print(job_line(state[0], state[1]), flush=True)
                reported[job_id] = state[0]
                summaries.remove(job_id)
        if reported and (args.any_ or not pending) and not jurors and not summaries:
            _print_next(reported)
            return 0 if all(_ok(r) for r in reported.values()) else 1
        if time.monotonic() >= deadline:
            _print_next(reported)
            print("pending: " + " ".join(pending + list(jurors) + summaries), flush=True)
            return 2
        time.sleep(max(0.0, min(args.interval, deadline - time.monotonic())))


def _safe_read(data_dir: Path, job_id: str):
    try:
        return jobstore.read_job(data_dir, job_id)
    except ValueError:
        return None


if __name__ == "__main__":
    sys.exit(main())
