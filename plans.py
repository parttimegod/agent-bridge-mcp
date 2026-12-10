"""Two-stage dispatch plan files: data/plans/<id>.json (spec 6.6)."""
from __future__ import annotations

import errno
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

PLAN_TTL_SECONDS = 3 * 3600
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class PlanNotFound(Exception): ...
class PlanExpired(Exception): ...
class PlanAlreadyRun(Exception): ...


def _dir(data_dir: Path) -> Path:
    return Path(data_dir) / "plans"


def _path(data_dir: Path, plan_id: str) -> Path:
    if not isinstance(plan_id, str) or not _ID_RE.fullmatch(plan_id):
        raise PlanNotFound(str(plan_id))
    return _dir(data_dir) / f"{plan_id}.json"


def _write(path: Path, plan: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        if tmp.exists():
            tmp.unlink()


def _read(data_dir: Path, plan_id: str) -> dict:
    path = _path(data_dir, plan_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        raise PlanNotFound(plan_id) from None


def save_plan(data_dir: Path, plan: dict, now: float) -> dict:
    plan = dict(plan)
    plan.setdefault("plan_id", uuid.uuid4().hex[:12])
    plan["created_at"] = now
    plan["expires_at"] = now + PLAN_TTL_SECONDS
    _write(_path(data_dir, plan["plan_id"]), plan)
    return plan


def load_plan(data_dir: Path, plan_id: str, now: float) -> dict:
    plan = _read(data_dir, plan_id)
    if now > plan.get("expires_at", 0):
        raise PlanExpired(plan_id)
    return plan


@contextmanager
def _file_lock(path, deadline, name):
    """Hold a persistent lock file by handle; only the OS releases ownership."""
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            # locking() locks a byte range, including bytes beyond EOF.
            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            def release():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"state file busy: {name}")
                time.sleep(0.01)
        try:
            yield
        finally:
            try:
                release()
            except Exception:
                pass
    finally:
        try:
            handle.close()
        except Exception:
            pass


def mark_started(data_dir: Path, plan_id: str, now: float) -> dict:
    path = _path(data_dir, plan_id)
    if not path.is_file():
        raise PlanNotFound(plan_id)
    with _file_lock(path.with_suffix(".lock"), time.monotonic() + 5, plan_id):
        plan = load_plan(data_dir, plan_id, now)
        if plan.get("started_at") is not None:
            raise PlanAlreadyRun(plan_id)
        plan["started_at"] = now
        _write(path, plan)
        return plan


def cleanup_plans(data_dir: Path, now: float, keep_seconds: float = 86400) -> int:
    d = _dir(data_dir)
    if not d.is_dir():
        return 0
    removed = 0
    for f in d.iterdir():
        if f.suffix not in (".json", ".tmp"):
            continue
        try:
            if f.suffix == ".tmp":
                stale = f.stat().st_mtime < now - keep_seconds
            else:
                stale = json.loads(f.read_text(encoding="utf-8")).get("expires_at", 0) < now - keep_seconds
        except (OSError, ValueError, AttributeError):
            stale = True
        if stale:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    return removed
