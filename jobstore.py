"""On-disk records for background jobs, including the legacy flat layout."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path


TERMINAL = frozenset({"done", "failed", "cancelled"})
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


def job_dir(data_dir: Path, job_id: str) -> Path:
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError(f"Invalid job id: {job_id!r}")
    return data_dir / "jobs" / job_id


def _windows_process_identity(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    get_process_times = kernel32.GetProcessTimes
    filetime_pointer = ctypes.POINTER(wintypes.FILETIME)
    get_process_times.argtypes = (wintypes.HANDLE, filetime_pointer, filetime_pointer,
                                 filetime_pointer, filetime_pointer)
    get_process_times.restype = wintypes.BOOL
    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    get_exit_code.restype = wintypes.BOOL

    handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not get_process_times(handle, ctypes.byref(created), ctypes.byref(exited),
                                 ctypes.byref(kernel), ctypes.byref(user)):
            return None
        exit_code = wintypes.DWORD()
        if not get_exit_code(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        close_handle(handle)


def process_identity(pid: int) -> str | None:
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return None
    if os.name == "nt":
        return _windows_process_identity(pid)

    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        pass
    else:
        # The command name can contain spaces and parentheses. Field 3 follows it.
        fields = stat.rsplit(b")", 1)[-1].split()
        if len(fields) >= 20:
            if fields[0] in (b"Z", b"X", b"x"):
                return None
            return fields[19].decode("ascii")

    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        return None
    return f"pid:{pid}"


def owner_fields() -> dict:
    pid = os.getpid()
    return {"server_pid": pid, "server_started": process_identity(pid)}


def owner_alive(record: dict) -> bool:
    identity = process_identity(record.get("server_pid"))
    return identity is not None and record.get("server_started", identity) == identity


def effective_status(record: dict) -> str:
    status = record.get("status", "")
    if status == "running" and not owner_alive(record):
        return "lost"
    return status


def successor_id(record: dict) -> str:
    """Id of the job that took over from record: a continuation, else its fix round."""
    return record.get("continued_by") or record.get("fix_job_id") or ""


def chain_tail(data_dir: Path, record: dict) -> dict | None:
    """The last job reached by following continuations and fix rounds from record, else None."""
    seen = {record.get("job_id")}
    current, tail = record, None
    while (next_id := successor_id(current)) and next_id not in seen:
        seen.add(next_id)
        try:
            found = read_job(data_dir, next_id)
        except ValueError:
            return tail
        if found is None:
            return tail
        current = tail = found
    return tail


def next_step(record: dict) -> str | None:
    """What the orchestrator does next with a finished dispatch writer job; None for any other job."""
    if effective_status(record) != "done" or not record.get("plan_id") or not record.get("branch"):
        return None
    if record.get("jury_summary_for"):
        return None
    job_id = record.get("job_id", "")
    checks = record.get("checks")
    failed = isinstance(checks, dict) and checks.get("passed") is False
    if failed:
        return (f'checks still fail: continue_job("{job_id}", note=...) or fix a few lines yourself; '
                "then review before merge")
    if record.get("review_fixes"):
        return ("review fixes are in: read the diff; a problem you still see goes back with "
                f'continue_job("{job_id}", note=<what is wrong>) before you merge; '
                "fix it yourself only when it is a few lines; then merge")
    base = str(record.get("base") or "")
    if len(base) >= 40 and re.fullmatch(r"[0-9a-fA-F]+", base):
        base = base[:10]
    return (f'review before merge: plan_dispatch a read task with jury 2 over '
            f'"git diff {base} {record["branch"]}" with the spec in its inputs; send findings back with '
            f'continue_job("{job_id}", from_review=<summary or juror job id>); then merge')


def _atomic_write(path: Path, content: str) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, prefix=f".{path.name}.",
                                         suffix=".tmp", delete=False) as temporary:
            temp_path = Path(temporary.name)
            temporary.write(content)
        # A concurrent reader on Windows can briefly prevent replacement.
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(temp_path, path)
                return
            except PermissionError:
                if os.name != "nt" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _write_json(path: Path, value: dict) -> None:
    _atomic_write(path, json.dumps(value, ensure_ascii=False))


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def create_job(data_dir: Path, record: dict, brief: str) -> Path:
    folder = job_dir(data_dir, record["job_id"])
    record = record.copy()
    record.setdefault("server_pid", os.getpid())
    if "server_started" not in record:
        record["server_started"] = process_identity(record["server_pid"])

    folder.mkdir(parents=True, exist_ok=True)
    _atomic_write(folder / "brief.md", brief)
    _write_json(folder / "job.json", record)
    return folder


def _find_record(folder: Path) -> tuple[Path, dict | None]:
    path = folder / "job.json"
    record = _read_json(path)
    if record is not None:
        return path, record
    path = folder.with_suffix(".json")
    return path, _read_json(path)


def update_job(data_dir: Path, job_id: str, changes: dict) -> dict | None:
    path, record = _find_record(job_dir(data_dir, job_id))
    if record is None:
        return None
    record.update(changes)
    _write_json(path, record)
    return record


def read_job(data_dir: Path, job_id: str) -> dict | None:
    _, record = _find_record(job_dir(data_dir, job_id))
    return record


def output_paths(data_dir: Path, job_id: str) -> tuple[Path, Path]:
    folder = job_dir(data_dir, job_id)
    return folder / "events.log", folder / "stderr.log"


def write_result(data_dir: Path, job_id: str, result: dict) -> None:
    folder = job_dir(data_dir, job_id)
    folder.mkdir(parents=True, exist_ok=True)
    _write_json(folder / "result.json", result)


def read_result(data_dir: Path, job_id: str) -> dict | None:
    folder = job_dir(data_dir, job_id)
    result = _read_json(folder / "result.json")
    if result is not None:
        return result
    legacy = _read_json(folder.with_suffix(".json"))
    result = legacy.get("result") if legacy is not None else None
    return result if isinstance(result, dict) else None


def _entries(data_dir: Path) -> Iterator[tuple[str, Path, bool, dict]]:
    for path in (data_dir / "jobs").glob("*"):
        if path.is_symlink():
            continue
        directory = path.is_dir()
        job_id = path.name if directory else path.stem
        if not _JOB_ID.fullmatch(job_id) or (not directory and path.suffix != ".json"):
            continue
        record = _read_json(path / "job.json" if directory else path)
        if record is not None:
            yield job_id, path, directory, record


def list_jobs(data_dir: Path) -> list[dict]:
    jobs = {}
    for job_id, _, directory, record in _entries(data_dir):
        if directory or job_id not in jobs:
            jobs[job_id] = record
    return sorted(jobs.values(), key=lambda record: record.get("started_at") or 0,
                  reverse=True)


def running_counts(data_dir: Path) -> dict[str, int]:
    counts = {}
    for record in list_jobs(data_dir):
        agent = record.get("agent")
        if isinstance(agent, str) and effective_status(record) == "running":
            counts[agent] = counts.get(agent, 0) + 1
    return counts


def cleanup(data_dir: Path, max_age_days: float = 7, now: float | None = None) -> int:
    cutoff = (time.time() if now is None else now) - max_age_days * 86400
    removed = 0
    for _, path, directory, record in _entries(data_dir):
        if effective_status(record) == "running":
            continue
        try:
            finished_at = record.get("finished_at")
            if not isinstance(finished_at, (int, float)):
                finished_at = path.stat().st_mtime
            if finished_at < cutoff:
                if directory:
                    shutil.rmtree(path)
                else:
                    path.unlink()
                removed += 1
        except OSError:
            continue
    # Folders without job.json (jury inputs) age out by their mtime.
    jobs = data_dir / "jobs"
    for path in (jobs.iterdir() if jobs.is_dir() else ()):
        if path.is_symlink() or not path.is_dir() or (path / "job.json").exists():
            continue
        try:
            if path.stat().st_mtime < cutoff:
                shutil.rmtree(path)
                removed += 1
        except OSError:
            continue
    return removed
