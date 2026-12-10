"""Plan, launch, and finalize adaptive dispatch jobs."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path
from typing import Awaitable, Callable

import briefs
import checks
import jobstore
import jury
import plans
import secrets_guard
import transfer
import worktrees
from budget import LEVEL_RANK, model_group
from capabilities import lanes_for
from costs import CostModel, overlap_share, quota_delta
from peek import peek
from routing import Decision, QuotaView, RoutingConfig, TaskSpec, route


_GIT_ERRORS = (OSError, subprocess.SubprocessError)
_WAIT_SCRIPT = Path(__file__).with_name("bridge_wait.py")
_SELF_LANE_WARNING = "self lane ranked last"  # shown once in the plan's warnings, not per task


def _repo_dirty(root: Path) -> bool:
    return bool(worktrees.git(["--no-optional-locks", "status", "--porcelain=v1", "-z",
                               "--untracked-files=normal"], root))


def _writer_path(path: Path) -> Path:
    path = path.resolve(strict=True)
    if not path.is_dir():
        raise NotADirectoryError(str(path))
    home = Path.home().resolve()
    if path == home or path == Path(path.anchor):
        raise PermissionError(f"CWD_NOT_ALLOWED: {path}")
    if path.is_relative_to(home):
        first = path.relative_to(home).parts[0].lower()
        if first.startswith(".claude") or first in {".codex", ".gemini"}:
            raise PermissionError(f"CWD_NOT_ALLOWED: {path}")
    return path


def _mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _persist_plan(data_dir: Path, plan: dict) -> None:
    plans._write(plans._path(data_dir, plan["plan_id"]), plan)


@dataclass
class Deps:
    data_dir: Path
    manifest: dict
    verified: dict
    costs: CostModel
    budget_report: Callable[[list | None], dict]
    own_usage: Callable[[str], list | None]
    running: Callable[[], dict[str, int]]
    cooldowns: Callable[[], frozenset]
    start_job: Callable[[dict], Awaitable[str]]
    refresh_quota: Callable[[str], Awaitable[dict | None]]
    fix_round: Callable[[dict, str], Awaitable[str | None]]
    now: Callable[[], float]
    observe_cost: Callable[..., None] | None = None
    save_plan: Callable[[Path, dict, float], dict] = plans.save_plan
    load_plan: Callable[[Path, str, float], dict] = plans.load_plan
    mark_started: Callable[[Path, str, float], dict] = plans.mark_started
    writer_path: Callable[[Path], Path] = _writer_path
    repo_root: Callable[[Path], Path | None] = worktrees.repo_root
    repo_dirty: Callable[[Path], bool] = _repo_dirty
    ensure_repo: Callable[[Path], dict] = worktrees.ensure_repo
    base_for_worktrees: Callable[[Path], dict] = worktrees.base_for_worktrees
    add_worktree: Callable[[Path, str, str, Path], Path] = worktrees.add_worktree
    mkdir: Callable[[Path], None] = _mkdir
    commit_all: Callable[[Path, str], str | None] = worktrees.commit_all
    changed_files: Callable[[Path, str, str], list[str]] = worktrees.changed_files
    diff_stat: Callable[[Path, str, str], str] = worktrees.diff_stat
    run_done: Callable[[str, Path], checks.CheckResult] = checks.run_done
    list_jobs: Callable[[Path], list[dict]] = jobstore.list_jobs
    effective_status: Callable[[dict], str] = jobstore.effective_status
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    monotonic: Callable[[], float] = time.monotonic
    persist_plan: Callable[[Path, dict], None] = _persist_plan
    update_job: Callable[[Path, str, dict], dict | None] = jobstore.update_job
    auto_continue: str = "auto"
    # Cancels a running job (a jury summary made stale by a newer member report); None when unsupported.
    cancel_job: Callable[[str], None] | None = None


class QuotaViews(dict):
    """Department views by quota key, plus "<key>:<group>" views for departments with quota groups."""
    model_groups: dict[str, dict]


def _view(level: str, buckets: list) -> QuotaView:
    five_hour = min((b["left"] for b in buckets if b["window_minutes"] == 300), default=None)
    weekly = min((b for b in buckets if b["window_minutes"] == 10080), key=lambda b: b["left"], default=None)
    return QuotaView(level, five_hour, weekly["left"] if weekly else None,
                     weekly.get("pace") if weekly else None,
                     (1 - five_hour) * 100 if five_hour is not None else None)


def quota_views(report: dict) -> dict[str, QuotaView]:
    views = QuotaViews()
    views.model_groups = {}
    for name, department in report["departments"].items():
        buckets = department["buckets"]
        views[name] = _view(department["level"], buckets)
        if department.get("model_groups"):
            views.model_groups[name] = department["model_groups"]
            levels = department.get("groups") or {}
            for group in dict.fromkeys(b.get("group") for b in buckets if b.get("group")):
                views[f"{name}:{group}"] = _view(levels.get(group, department["level"]),
                                                 [b for b in buckets if b.get("group") == group])
    return views


def view_for_model(quotas: dict, key: str | None, model: str = "") -> QuotaView | None:
    """The view of the quota group the model draws on; the department view when it has no groups."""
    groups = (getattr(quotas, "model_groups", None) or {}).get(key)
    group = model_group(model, groups) if groups and model else None
    if group:
        # No reading for the model's group is no reading: another group's buckets would mislead.
        return quotas.get(f"{key}:{group}")
    return quotas.get(key)


def _error(code: str, **fields) -> dict:
    return {"ok": False, "error": code, **fields}


def _route(tasks: dict[str, briefs.Brief], deps: Deps, orchestrator: str, urgent: bool,
           own_usage: str) -> tuple[list[Decision], dict[str, QuotaView]]:
    specs = [TaskSpec(task.id, task.needs, task.size, task.writes, task.pin, task.jury,
                      task.writes and bool(task.done)) for task in tasks.values()]
    quotas = quota_views(deps.budget_report(deps.own_usage(own_usage)))
    decisions = route(specs, lanes_for(deps.manifest, orchestrator, deps.verified),
                      quotas, deps.running(), deps.costs.estimate, urgent=urgent,
                      cooldowns=deps.cooldowns())
    return decisions, quotas


def _route_followup(task: briefs.Brief, deps: Deps, orchestrator: str, *,
                    urgent: bool = False, exclude: str = "", summary: bool = False,
                    finishing: str = "") -> tuple[Decision, dict[str, QuotaView]]:
    spec = TaskSpec(task.id, task.needs, task.size, task.writes, task.pin,
                    has_done_command=task.writes and bool(task.done))
    quotas = quota_views(deps.budget_report(deps.own_usage("")))
    lanes = [lane for lane in lanes_for(deps.manifest, orchestrator, deps.verified)
             if not lane.is_self and (not summary or "edit" not in lane.caps)]
    running = deps.running()
    if finishing in running:
        running = {**running, finishing: max(0, running[finishing] - 1)}
    cooldowns = deps.cooldowns() | ({exclude} if exclude else set())
    options = dict(urgent=urgent, cooldowns=cooldowns)
    decision, = route([spec], lanes, quotas, running, deps.costs.estimate, **options)
    if summary and decision.lane is not None:
        choices = [route([spec], [lane], quotas, running, deps.costs.estimate, **options)[0]
                   for lane in lanes]

        def cost(choice):
            quota = quotas.get(choice.lane.quota_key, QuotaView("unknown", None, None, None))
            rank = LEVEL_RANK[quota.level]
            config = RoutingConfig()
            left = quota.left_5h if quota.left_5h is not None else config.unknown_left
            if left - choice.cost_5h < config.save_5h_left:
                rank = max(rank, LEVEL_RANK["save"])
            return (max(rank, 1), choice.cost_5h, choice.cost_week, choice.queued)

        decision = min((choice for choice in choices if choice.lane is not None), key=cost)
    return decision, quotas


def _decision_error(decisions: list[Decision]) -> dict | None:
    unavailable = {d.task_id: d.reason for d in decisions if d.lane is None}
    if unavailable:
        return _error("NO_LANE", tasks=unavailable)
    return None


def _git_facts(task: briefs.Brief, deps: Deps) -> dict:
    cwd = deps.writer_path(Path(task.cwd))
    root = deps.repo_root(cwd)
    if root is not None:
        root = deps.writer_path(root)
    return {"repo": str(root) if root is not None else None, "init": root is None,
            "dirty": deps.repo_dirty(root) if root is not None else False}


_INTERPRETERS = frozenset({"cmd", "cmd.exe", "powershell", "pwsh", "python", "python3", "py", "node",
                           "bash", "sh", "uv", "poetry"})


def _relative_done_warning(task: briefs.Brief) -> str:
    """A warning when the done command starts with a relative path git does not track in cwd."""
    tokens = [a or b or c for a, b, c in re.findall(r"""&|"([^"]*)"|'([^']*)'|(\S+)""", task.done) if a or b or c]
    candidates = tokens[:1]
    if tokens and Path(tokens[0].replace("\\", "/")).name.lower().removesuffix(".exe") in _INTERPRETERS:
        candidates += [t for t in tokens[1:3] if t[:1] not in "-/"]
    for first in candidates:
        if "/" not in first and "\\" not in first:
            continue
        if first[0] in "/\\~$%" or re.match(r"[A-Za-z]:", first):
            continue
        parts = [part for part in re.split(r"[/\\]+", first) if part not in ("", ".")]
        if len(parts) < 2 or parts[0] == "..":
            continue
        try:
            listed = subprocess.run(["git", "ls-files", "--", parts[0]], cwd=task.cwd, capture_output=True,
                                    text=True, timeout=30, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
        if not listed:
            return (f"done: {parts[0]} is relative and not in git; a bridge worktree will not have it, "
                    "use an absolute path")
    return ""


def _safe_id(job_id: str) -> bool:
    try:
        jobstore.job_dir(Path("."), job_id)
    except ValueError:
        return False
    return True


def _review_inputs(job_id: str, deps: Deps, *, warnings: list[str] | None = None) -> tuple[list[str], str]:
    """Paths of a finished review's reports (and summary, if any), or a problem text.

    job_id is a jury summary job or any finished member of a jury group.
    """
    record = jobstore.read_job(deps.data_dir, job_id) if _safe_id(job_id) else None
    if record is None:
        return [], f"from_review: unknown job id {job_id}"
    group = record.get("jury_summary_for")
    plan_id, task_id = record.get("plan_id"), record.get("task_id")
    try:
        plan = _started_plan(plan_id, deps) if _safe_id(plan_id) and (not group or warnings is not None) else {}
    except OSError as exc:
        return [], f"from_review: cannot read review {job_id}: {exc}"
    review_group = plan.get("jury_groups", {}).get(task_id, {})
    juror = False
    if not group:
        if isinstance(plan_id, str) and isinstance(task_id, str) and plan_id and task_id:
            candidate = jury.group_id(plan_id, task_id)
            try:
                inputs = jobstore.job_dir(deps.data_dir, candidate) / "inputs"
                if review_group or inputs.is_dir():
                    group, juror = candidate, True
            except ValueError:
                pass
    if not group:
        return [], f"from_review: {job_id} is not a jury summary job"
    kind = "jury member" if juror else "summary job"
    status = deps.effective_status(record)
    if status != "done":
        return [], f"from_review: {kind} {job_id} is {status or 'unfinished'}, not done"
    result = jobstore.read_result(deps.data_dir, job_id) or {}
    if not result.get("ok", True):
        return [], f"from_review: {kind} {job_id} did not succeed"
    try:
        if juror and review_group:
            for member in review_group["members"]:
                member_id = member["job_id"]
                if member_id:
                    other = jobstore.read_job(deps.data_dir, member_id)
                    # A continuation or replacement of the member brings a newer report.
                    seen = {member_id}
                    while other and (later := other.get("continued_by") or other.get("jury_replaced_by")) \
                            and later not in seen:
                        seen.add(later)
                        successor = jobstore.read_job(deps.data_dir, later)
                        if successor is None:
                            break
                        member_id, other = later, successor
                    status = deps.effective_status(other) if other else "lost"
                    if status not in jury.TERMINAL:
                        return [], f"from_review: jury collection is unfinished; member {member_id} is {status}"
            if task_id not in plan.get("jury_summaries", {}):
                return [], f"from_review: jury collection is unfinished for {task_id}"
        settled = plan.get("jury_summaries", {}).get(task_id) if juror else None
        if settled is not None:
            # The plan names the summary of the newest member reports; an older one is stale.
            summary_id = settled.get("jury_summary_job_id")
        else:
            summary_id = job_id if not juror else next(
                (job["job_id"] for job in jobstore.list_jobs(deps.data_dir)
                 if job.get("jury_summary_for") == group), None)
        paths = []
        if summary_id:
            if summary_id == job_id:
                summary_result = result
            else:
                summary_record = jobstore.read_job(deps.data_dir, summary_id) or {}
                if deps.effective_status(summary_record) != "done":
                    summary_id = None
                summary_result = jobstore.read_result(deps.data_dir, summary_id) if summary_id else {}
                if summary_id and not (summary_result or {}).get("ok", True):
                    summary_id = None
        if summary_id:
            text = str(summary_result.get("output") or "")
            if summary_result.get("output_file"):
                try:
                    text = (deps.data_dir / "outputs" / f"{summary_id}.txt").read_text(encoding="utf-8")
                except OSError:
                    pass
            folder = jobstore.job_dir(deps.data_dir, summary_id)
            folder.mkdir(parents=True, exist_ok=True)
            summary = folder / "summary.md"
            summary.write_text(text, encoding="utf-8")
            paths.append(str(summary.resolve()))
        inputs = jobstore.job_dir(deps.data_dir, group) / "inputs"
        members = jury.member_output_paths(inputs)
        if not paths and not members:
            return [], f"from_review: no member reports or summary for {group}"
        if warnings is not None:
            member_names = {path.name for path in members}
            if not juror:
                groups = plan.get("jury_groups", {})
                review_group = next((g for g in groups.values() if g["group_id"] == group), {})
            for member in review_group.get("members", []):
                if member["job_id"]:
                    continue
                path = jury.self_report_path(deps.data_dir, group, member["member"])
                if path.name not in member_names:
                    warnings.append(f"REVIEW_SELF_MISSING: member {member['member']} (self) wrote no report "
                                    f"at {path}; put what you accept from it in note")
    except (OSError, ValueError) as exc:
        return [], f"from_review: cannot read review {job_id}: {exc}"
    return paths + [str(p.resolve()) for p in members], ""


async def plan_dispatch(tasks: list[dict], deps: Deps, *, orchestrator: str = "claude-code",
                        urgent: bool = False, own_usage: str = "") -> dict:
    parsed = {}
    problems = {}
    brief_warnings = {}
    duplicates = []
    tasks = list(tasks)
    for index, raw in enumerate(list(tasks), start=1):
        try:
            brief, issues, warnings = briefs.parse_task(raw)
        except TypeError:
            brief, issues, warnings = None, ["task: invalid field type"], []
        if brief and brief.from_review:
            paths, issue = await asyncio.to_thread(_review_inputs, brief.from_review, deps)
            if issue:
                issues = [*issues, issue]
            else:
                brief.inputs = brief.inputs + paths
                tasks[index - 1] = {**raw, "inputs": brief.inputs}
        if brief and not brief.cwd.strip() and brief.needs & {"shell", "tests"}:
            issues = [*issues, "cwd: required for a task that needs shell or tests"]
        if brief and "private_data" not in brief.needs:
            reason = await asyncio.to_thread(secrets_guard.scan_task, brief)
            if reason:
                brief.needs = brief.needs | {"private_data"}
                tasks[index - 1] = {**tasks[index - 1], "needs": sorted(brief.needs)}
                warnings = [*warnings, f"PRIVATE_DATA_ADDED: {brief.id}: {reason}"]
        if issues:
            task_id = raw.get("id") if isinstance(raw, dict) else None
            key = task_id if isinstance(task_id, str) and task_id else f"#{index}"
            problems.setdefault(key, []).extend(issues)
        elif brief.id in parsed:
            duplicates.append(brief.id)
        else:
            parsed[brief.id] = brief
            brief_warnings[brief.id] = warnings
    if problems:
        return _error("BRIEF_INCOMPLETE", problems=problems)
    if duplicates:
        return _error("DUPLICATE_TASK_ID", tasks=list(dict.fromkeys(duplicates)))
    if orchestrator not in deps.manifest["self"]:
        return _error("INVALID_ORCHESTRATOR")

    decisions, _ = _route(parsed, deps, orchestrator, urgent, own_usage)
    if error := _decision_error(decisions):
        return error

    git_facts = {}
    for task in parsed.values():
        if task.writes:
            try:
                git_facts[task.id] = await asyncio.to_thread(_git_facts, task, deps)
            except PermissionError as exc:
                return _error("CWD_NOT_ALLOWED", task_id=task.id, detail=str(exc))
            except (FileNotFoundError, NotADirectoryError) as exc:
                return _error("INVALID_CWD", task_id=task.id, detail=str(exc))
            except _GIT_ERRORS as exc:
                return _error("GIT_PROBE_FAILED", task_id=task.id, detail=str(exc))

    for task in parsed.values():
        if task.writes and (warning := await asyncio.to_thread(_relative_done_warning, task)):
            brief_warnings[task.id] = [*brief_warnings[task.id], warning]

    rows = []
    totals = {}
    warnings = []
    for d in decisions:
        task = parsed[d.task_id]
        row_warnings = brief_warnings[task.id] + [w for w in d.warnings if not w.startswith(_SELF_LANE_WARNING)]
        warnings.extend(brief_warnings[task.id] + d.warnings)
        rows.append({
            "task_id": d.task_id, "member": d.member, "lane": d.lane.label, "model": d.model,
            "effort": d.effort, "reason": d.reason, "cost_5h": round(d.cost_5h, 3),
            "cost_week": round(d.cost_week, 3), "queued": d.queued, "writes": task.writes,
            "git": git_facts.get(task.id), "warnings": row_warnings,
        })
        total = totals.setdefault(d.lane.quota_key, {"cost_5h": 0.0, "cost_week": 0.0})
        total["cost_5h"] += d.cost_5h
        total["cost_week"] += d.cost_week
    for total in totals.values():
        for window, cost in total.items():
            total[window] = round(cost, 3)

    saved = deps.save_plan(deps.data_dir, {
        "orchestrator": orchestrator, "urgent": urgent, "raw_tasks": tasks, "tasks": rows,
        "brief_warnings": brief_warnings,
    }, deps.now())
    expires = datetime.fromtimestamp(saved["expires_at"], timezone.utc).isoformat()
    return {"ok": True, "plan_id": saved["plan_id"], "expires_at": expires,
            "orchestrator": orchestrator, "urgent": urgent, "tasks": rows, "totals": totals,
            "warnings": list(dict.fromkeys(warnings))}


def _apply_overrides(raw_tasks: list[dict], overrides: dict | None,
                     departments: dict) -> dict[str, briefs.Brief]:
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        raise ValueError("Expected an object keyed by task id")
    unknown = overrides.keys() - {task["id"] for task in raw_tasks}
    if unknown:
        raise ValueError(f"Unknown task ids: {', '.join(sorted(map(str, unknown)))}")
    tasks = {}
    for raw in raw_tasks:
        task_id = raw["id"]
        if task_id in overrides:
            override = overrides[task_id]
            if override == "skip":
                continue
            if (not isinstance(override, dict) or override.keys() != {"pin"}
                    or not isinstance(override["pin"], str)
                    or override["pin"] not in departments.keys() | {"self"}):
                raise ValueError(f"Invalid override for {task_id}")
            raw = {**raw, "pin": override["pin"]}
        task, _, _ = briefs.parse_task(raw)
        tasks[task_id] = task
    return tasks


def _rerouted(original: list[dict], decisions: list[Decision]) -> list[dict]:
    before = {(row["task_id"], row["member"]): row["lane"] for row in original}
    changes = []
    for d in decisions:
        lane = d.lane.label
        previous = before.pop((d.task_id, d.member), None)
        if lane != previous:
            changes.append({"task_id": d.task_id, "from": previous, "to": lane, "why": d.reason})
    active = {d.task_id for d in decisions}
    for (task_id, _), previous in before.items():
        if task_id in active:
            changes.append({"task_id": task_id, "from": previous, "to": None,
                            "why": "jury member is no longer available"})
    return changes


@dataclass
class _Workspace:
    cwd: str
    branch: str = ""
    worktree: str = ""
    base: str = ""
    dirty: bool = False
    source_root: Path | None = None


def _workspace(task: briefs.Brief, decision: Decision, plan_id: str, deps: Deps,
               bases: dict[Path, dict | None], warnings: list[str]) -> _Workspace:
    if not task.writes:
        return _Workspace(task.cwd)
    cwd = deps.writer_path(Path(task.cwd))
    root = deps.repo_root(cwd) or cwd
    root = deps.writer_path(root)
    if root not in bases:
        try:
            repo = deps.ensure_repo(root)
        except worktrees.RepoTooLarge:
            bases[root] = None
        else:
            bases[root] = deps.base_for_worktrees(repo["root"])
    snapshot = bases[root]
    if snapshot is None:
        if decision.lane.is_self:
            raise worktrees.RepoTooLarge(f"REPO_TOO_LARGE: Self writer requires a worktree in {root}")
        warnings.append(f"REPO_TOO_LARGE: writers in {root} run one after another")
        return _Workspace(str(cwd))

    suffix = f"-m{decision.member}" if decision.member else ""
    branch = f"task/{plan_id}-{task.id}{suffix}"
    digest = sha1(str(root).encode("utf-8")).hexdigest()[:10]
    parent = deps.data_dir / "worktrees" / digest
    relative = cwd.relative_to(root)
    tree = deps.add_worktree(root, snapshot["base"], branch, parent)
    worker_cwd = tree / relative
    if relative.parts:
        deps.mkdir(worker_cwd)
    return _Workspace(str(worker_cwd), branch, str(tree), snapshot["base"], snapshot["dirty"], root)


def _owned_pattern(pattern: str) -> Path:
    return Path(os.path.normpath(pattern.replace("\\", "/")))


def _render_for_workspace(task: briefs.Brief, workspace: _Workspace, *, report_path: str = "",
                          member_note: str = "") -> str:
    if not workspace.worktree:
        return briefs.render(task, report_path=report_path, member_note=member_note)
    owned = []
    for pattern in task.owned_paths:
        path = _owned_pattern(pattern)
        if path.is_absolute() and path.is_relative_to(workspace.source_root):
            target = Path(workspace.worktree) / path.relative_to(workspace.source_root)
            pattern = Path(os.path.relpath(target, workspace.cwd)).as_posix()
        owned.append(pattern)
    return briefs.render(replace(task, owned_paths=owned), worktree=workspace.cwd, report_path=report_path,
                         member_note=member_note)


def _quota_left(view: QuotaView | None) -> dict | None:
    return {"left_5h": view.left_5h, "left_week": view.left_week} if view else None


# A timeout is a safety net, not the expected duration: an L job on Codex took 11 minutes.
JOB_TIMEOUTS = {"S": 600, "M": 1800, "L": 3600}


def _job_spec(task, decision, plan, workspace, prompt, quotas):
    lane = decision.lane
    return {"agent": lane.department, "mode": lane.mode, "model": decision.model,
            "effort": decision.effort, "team": False, "prompt": prompt, "timeout_seconds": JOB_TIMEOUTS.get(task.size, 1800),
            "plan_id": plan["plan_id"], "task_id": task.id, "member": decision.member,
            "cwd": workspace.cwd, "branch": workspace.branch, "worktree": workspace.worktree,
            "base": workspace.base, "dirty": workspace.dirty, "done": task.done if task.writes else "",
            "owned_paths": task.owned_paths,
            "quota_before": _quota_left(view_for_model(quotas, lane.quota_key, decision.model)),
            "needs": sorted(task.needs), "size": task.size, "orchestrator": plan["orchestrator"],
            "urgent": plan["urgent"]}


async def run_dispatch(plan_id: str, deps: Deps, *, overrides: dict | None = None,
                       own_usage: str = "") -> dict:
    try:
        plan = deps.load_plan(deps.data_dir, plan_id, deps.now())
        if plan.get("started_at") is not None:
            return _error("PLAN_ALREADY_RUN")
        tasks = _apply_overrides(plan["raw_tasks"], overrides, deps.manifest["departments"])
    except plans.PlanNotFound:
        return _error("PLAN_NOT_FOUND")
    except plans.PlanExpired:
        return _error("PLAN_EXPIRED")
    except ValueError as exc:
        return _error("INVALID_OVERRIDES", detail=str(exc))

    # A plan can wait hours for approval: scan the inputs again, they may have changed since planning.
    rescan_warnings = {}
    for task in tasks.values():
        if "private_data" not in task.needs:
            reason = await asyncio.to_thread(secrets_guard.scan_task, task)
            if reason:
                task.needs = task.needs | {"private_data"}
                rescan_warnings[task.id] = f"PRIVATE_DATA_ADDED: {task.id}: {reason}"

    decisions, quotas = _route(tasks, deps, plan["orchestrator"], plan["urgent"], own_usage)
    if error := _decision_error(decisions):
        return error
    try:
        plan = await asyncio.to_thread(deps.mark_started, deps.data_dir, plan_id, deps.now())
    except plans.PlanNotFound:
        return _error("PLAN_NOT_FOUND")
    except plans.PlanExpired:
        return _error("PLAN_EXPIRED")
    except plans.PlanAlreadyRun:
        return _error("PLAN_ALREADY_RUN")
    changes = _rerouted(plan["tasks"], decisions)
    warnings = []
    jobs = []
    self_jobs = []
    failures = []
    bases = {}
    started = {}
    groups = {task.id: {"group_id": jury.group_id(plan_id, task.id), "plan_id": plan_id,
                        "task_id": task.id, "goal": task.goal, "cwd": task.cwd, "members": []}
              for task in tasks.values() if task.jury in (2, 3)}
    for d in decisions:
        task = tasks[d.task_id]
        lane = d.lane
        group = groups.get(task.id)
        warnings.extend(plan["brief_warnings"][task.id] + d.warnings)
        if task.id in rescan_warnings and rescan_warnings[task.id] not in warnings:
            warnings.append(rescan_warnings[task.id])
        workspace = None
        try:
            workspace = await asyncio.to_thread(_workspace, task, d, plan_id, deps, bases, warnings)
            row = {"task_id": task.id, "member": d.member, "model": d.model,
                   "branch": workspace.branch, "worktree": workspace.worktree}
            report_path = ""
            if lane.is_self and group:
                path = jury.self_report_path(deps.data_dir, group["group_id"], d.member)
                report_path = row["report_path"] = str(path)
            prompt = _render_for_workspace(task, workspace, report_path=report_path, member_note=d.brief_note)
            if lane.is_self:
                self_jobs.append({**row, "cwd": workspace.cwd, "brief": prompt})
                if group:
                    group["members"].append({"member": d.member, "job_id": "", "department": "self"})
                continue

            spec = _job_spec(task, d, plan, workspace, prompt, quotas)
            if lane.department in started:
                delay = started[lane.department] + lane.start_spacing_seconds - deps.monotonic()
                if delay > 0:
                    await deps.sleep(delay)
            try:
                job_id = await deps.start_job(spec)
            finally:
                started[lane.department] = deps.monotonic()
        except Exception as exc:
            code = "START_JOB_FAILED" if workspace else "WORKTREE_FAILED"
            recovery = f" ({workspace.branch} at {workspace.worktree})" if workspace and workspace.worktree else ""
            failures.append(f"{code}: {task.id}: {exc}{recovery}")
            continue
        jobs.append({**row, "lane": lane.label, "job_id": job_id})
        if group:
            group["members"].append({"member": d.member, "job_id": job_id, "department": lane.department})

    if groups:
        try:
            deps.persist_plan(deps.data_dir, {**plan, "jury_groups": groups})
        except Exception as exc:
            # The workers are already running; report them even though no summary can follow.
            warnings.append(f"JURY_GROUPS_NOT_SAVED: {exc}; no jury summary will be started")
            groups = {}
        else:
            for row in self_jobs:
                if report_path := row.get("report_path"):
                    try:
                        deps.mkdir(Path(report_path).parent)
                    except OSError as exc:
                        warnings.append(f"JURY_INPUTS_NOT_CREATED: {row['task_id']}: {exc}")
    # A fast worker may finish while another member is still being launched.
    for task_id in groups:
        try:
            settled = await _finish_jury(plan_id, task_id, deps)
            warnings.extend(settled.get("warnings", []))
        except Exception as exc:
            warnings.append(f"JURY_SUMMARY_FAILED: {exc}")

    wait_command = ""
    if jobs:
        ids = " ".join(job["job_id"] for job in jobs)
        wait_command = f'"{sys.executable}" "{_WAIT_SCRIPT}" {ids} --all'
        if Path(deps.data_dir).resolve() != _WAIT_SCRIPT.resolve().with_name("data"):
            wait_command += f' --data-dir "{deps.data_dir}"'
    result = {"ok": not failures, "plan_id": plan_id, "jobs": jobs, "self": self_jobs,
              "wait_command": wait_command, "rerouted": changes,
              "warnings": list(dict.fromkeys(warnings + failures))}
    if failures:
        result["error"] = "DISPATCH_FAILED"
    return result


def _started_plan(plan_id: str, deps: Deps) -> dict:
    # A running job can outlive the deadline for starting its plan.
    try:
        return deps.load_plan(deps.data_dir, plan_id, float("-inf"))
    except plans.PlanNotFound:
        return {}


def _job_task(record: dict, deps: Deps) -> dict:
    plan = _started_plan(record.get("plan_id", ""), deps)
    return next((task for task in plan.get("raw_tasks", ()) if task["id"] == record["task_id"]), {})


@asynccontextmanager
async def _state_lock(path: Path):
    # A contender must yield while the lock holder waits on a job launch.
    deadline = time.monotonic() + 5
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(plans._file_lock(path, time.monotonic(), path.name))
                break
            except TimeoutError:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.01)
        yield


def _adopt_member(group: dict, finishing: dict | None) -> bool:
    """Let a continuation or fix job take over the member slot of the job it replaces."""
    if not finishing:
        return False
    slots = group["members"]
    if any(m["job_id"] == finishing["job_id"] for m in slots):
        return False
    for slot in slots:
        if slot["job_id"] and slot["member"] == finishing.get("member"):
            slot["job_id"] = finishing["job_id"]
            slot["department"] = finishing.get("agent") or slot["department"]
            return True
    return False


async def _replace_member(plan_id: str, task_id: str, old_id: str, new_id: str, deps: Deps,
                          *, member: int = 0, department: str = "", failed: dict | None = None) -> None:
    path = plans._path(deps.data_dir, plan_id).with_suffix(".lock")
    async with _state_lock(path):
        plan = _started_plan(plan_id, deps)
        group = plan.get("jury_groups", {}).get(task_id)
        for slot in (group or {}).get("members", ()):
            # The new job may already have taken the slot when it finished first.
            if slot["job_id"] == old_id or (member and slot["job_id"] == new_id and slot["member"] == member):
                slot["job_id"] = new_id
                if department:
                    slot["department"] = department
                if failed:
                    slot.setdefault("failed", []).append(failed)
                deps.persist_plan(deps.data_dir, plan)
                return


def _replaceable(record: dict, result: dict) -> bool:
    """A read-only bridge juror without a usable report that the bridge may restart once.

    Writer jurors (with a worktree) are never replaced; a jury short of reports degrades instead.
    """
    return not (jury.usable_result(result) or result.get("error") == "CANCELLED" or record.get("worktree")
                or record.get("jury_summary_for") or record.get("jury_replacement_for"))


async def _replace_failed_juror(record: dict, deps: Deps) -> dict:
    """Restart a read-only juror that failed or returned an empty report, once per member slot.

    The replacement gets the same brief and is routed again, on another department when one qualifies.
    """
    result = record.get("result") or {}
    if not _replaceable(record, result):
        return {}
    plan = _started_plan(record["plan_id"], deps)
    group = plan.get("jury_groups", {}).get(record["task_id"])
    if not group:
        # The plan saves the jury group once every member has started; _finish_jury replaces it then.
        return {"jury_replacement_pending": True}
    slot = next((m for m in group.get("members", ()) if m["job_id"]
                 and m["member"] == record.get("member")), None)
    if slot is None or slot.get("failed") or (
            slot["job_id"] != record["job_id"] and not record.get("continued_from")):
        return {}
    new_id, department, error, warnings = await _start_replacement(record, result, plan, deps)
    if not new_id:
        return {"warnings": warnings}
    await _replace_member(record["plan_id"], record["task_id"], slot["job_id"], new_id, deps,
                          member=record["member"], department=department,
                          failed={"job_id": record["job_id"], "error": error})
    return {"jury_replaced_by": new_id, "warnings": warnings}


async def _start_replacement(record: dict, result: dict, plan: dict,
                             deps: Deps) -> tuple[str, str, str, list[str]]:
    """Start a replacement juror; return its job id (empty when none started), department, error and warnings."""
    error = jury.member_error("done" if result.get("ok") else "failed", result)
    raw = next((task for task in plan.get("raw_tasks", ()) if task["id"] == record["task_id"]), {})
    needs = record.get("needs", raw.get("needs"))
    size = record.get("size", raw.get("size"))
    orchestrator = record.get("orchestrator", plan.get("orchestrator"))
    origin_id = record.get("original_brief_job_id") or record["job_id"]
    prompt = (jobstore.read_job(deps.data_dir, origin_id) or {}).get("prompt") or record.get("prompt")
    if needs is None or size is None or orchestrator not in deps.manifest["self"] or not prompt:
        return "", "", error, [f"JURY_REPLACEMENT_FAILED: member {record['member']}: the task is unavailable"]
    task, problems, _ = briefs.parse_task({
        "id": record["task_id"], "goal": raw.get("goal") or record["task_id"],
        "inputs": [], "needs": needs, "size": size, "output": raw.get("output") or "Finish the brief.",
        "done": "Finish the brief.", "cwd": record["cwd"]})
    if problems:
        return "", "", error, [f"JURY_REPLACEMENT_FAILED: member {record['member']}: {'; '.join(problems)}"]
    urgent = record.get("urgent", plan.get("urgent", False))
    decision, quotas = _route_followup(task, deps, orchestrator, urgent=urgent, exclude=record["agent"],
                                       finishing=record["agent"])
    if decision.lane is None:
        decision, quotas = _route_followup(task, deps, orchestrator, urgent=urgent, finishing=record["agent"])
    if decision.lane is None:
        return "", "", error, [f"JURY_REPLACEMENT_NO_LANE: member {record['member']}: {decision.reason}"]
    if decision.lane.department in {"codex", "antigravity"} and "private_data" in task.needs:
        return "", "", error, [f"JURY_REPLACEMENT_FAILED: member {record['member']}: "
                               "a task with private_data cannot move to " + decision.lane.department]
    spec = _job_spec(task, decision, {"plan_id": record["plan_id"], "orchestrator": orchestrator,
                                     "urgent": urgent}, _Workspace(record["cwd"]), prompt, quotas)
    spec.update(member=record["member"], timeout_seconds=record.get("timeout_seconds", spec["timeout_seconds"]),
                jury_replacement_for=record["job_id"], original_brief_job_id=origin_id)
    try:
        new_id = await deps.start_job(spec)
    except Exception as exc:
        return "", "", error, [f"JURY_REPLACEMENT_FAILED: member {record['member']}: {exc}"]
    return new_id, decision.lane.department, error, [
        f"JURY_MEMBER_REPLACED: member {record['member']} ({record['agent']}, {error.split(':')[0]}) "
        f"restarted once as {new_id} on {decision.lane.label}; the summary waits for it"]


async def _replace_pending(plan: dict, group: dict, deps: Deps) -> tuple[bool, list[str]]:
    """Replace members that failed before the plan held their jury group; the caller holds the plan lock."""
    started, warnings = False, []
    for slot in group["members"]:
        if not slot["job_id"] or slot.get("failed"):
            continue
        record = jobstore.read_job(deps.data_dir, slot["job_id"])
        if not record or not record.get("jury_replacement_pending") \
                or deps.effective_status(record) not in jobstore.TERMINAL:
            continue
        result = jobstore.read_result(deps.data_dir, record["job_id"]) or {}
        new_id, department, error, notes = await _start_replacement(record, result, plan, deps)
        warnings += notes
        update = {"jury_replacement_pending": None, "warnings": list(record.get("warnings") or []) + notes}
        if new_id:
            started = True
            slot.setdefault("failed", []).append({"job_id": record["job_id"], "error": error})
            slot["job_id"], slot["department"] = new_id, department
            update["jury_replaced_by"] = new_id
        deps.update_job(deps.data_dir, record["job_id"], update)
    return started, warnings


async def _keep_earlier_report(record: dict, deps: Deps) -> dict:
    """A continuation without a usable report leaves the member's earlier usable report in the jury."""
    result = record.get("result") or {}
    if jury.usable_result(result) or not record.get("continued_from"):
        return {}
    earlier_id, seen = record["continued_from"], {record["job_id"]}
    while earlier_id and earlier_id not in seen:
        seen.add(earlier_id)
        earlier = jobstore.read_job(deps.data_dir, earlier_id)
        if earlier is None:
            return {}
        if deps.effective_status(earlier) == "done" and jury.usable_result(
                jobstore.read_result(deps.data_dir, earlier_id)):
            break
        earlier_id = earlier.get("continued_from")
    else:
        return {}
    path = plans._path(deps.data_dir, record["plan_id"]).with_suffix(".lock")
    async with _state_lock(path):
        plan = _started_plan(record["plan_id"], deps)
        group = plan.get("jury_groups", {}).get(record["task_id"])
        slot = next((m for m in (group or {}).get("members", ()) if m["job_id"]
                     and m["member"] == record.get("member")), None)
        if slot is None:
            return {}
        if slot["job_id"] != earlier_id:
            slot["job_id"], slot["department"] = earlier_id, earlier.get("agent") or slot["department"]
            deps.persist_plan(deps.data_dir, plan)
    error = jury.member_error("done" if result.get("ok") else "failed", result)
    return {"jury_member_kept": earlier_id, "warnings": [
        f"JURY_MEMBER_KEPT: member {record['member']} keeps the report of {earlier_id}; "
        f"continuation {record['job_id']} has none ({error})"]}


def _unsettled(plan: dict, task_id: str) -> bool:
    """The jury has no settled outcome for its current members."""
    group = plan.get("jury_groups", {}).get(task_id)
    if not group:
        return False
    if task_id not in plan.get("jury_summaries", {}):
        return True
    known = plan.get("jury_summary_members", {}).get(task_id)
    return known is not None and known != [m["job_id"] for m in group["members"] if m["job_id"]]


def jury_unsettled(data_dir: Path, record: dict) -> bool:
    """Cheap check for the runner: should settle_jury run once this member's status is terminal?"""
    if not record.get("member") or not record.get("plan_id") or not record.get("task_id"):
        return False
    try:
        plan = plans.load_plan(data_dir, record["plan_id"], float("-inf"))
    except Exception:
        return False
    return _unsettled(plan, record["task_id"])


async def settle_jury(record: dict, deps: Deps) -> dict:
    """Settle a jury once a member's status is terminal.

    Members that finish together each see the other still running while they finalize; the last one
    to turn terminal settles the jury here.
    """
    if not record.get("member") or not record.get("plan_id") or not record.get("task_id"):
        return {}
    if not _unsettled(_started_plan(record["plan_id"], deps), record["task_id"]):
        return {}
    return await _finish_jury(record["plan_id"], record["task_id"], deps)


async def _finish_jury(plan_id: str, task_id: str, deps: Deps, finishing: dict | None = None) -> dict:
    group = _started_plan(plan_id, deps).get("jury_groups", {}).get(task_id)
    if not group:
        return {}
    current = finishing["job_id"] if finishing else None
    probe = {**group, "members": [dict(m) for m in group["members"]]}
    if not any(m["job_id"] for m in probe["members"]) or (
            current and not any(m["job_id"] == current for m in probe["members"])
            and not _adopt_member(probe, finishing)):
        return {}
    path = plans._path(deps.data_dir, plan_id).with_suffix(".lock")
    async with _state_lock(path):
        plan = _started_plan(plan_id, deps)
        group = plan.get("jury_groups", {}).get(task_id)
        if not group:
            return {}
        adopted = _adopt_member(group, finishing)
        replaced, notes = await _replace_pending(plan, group, deps)
        if adopted or replaced:
            deps.persist_plan(deps.data_dir, plan)
        if replaced:
            # The replacement settles the jury once it finishes.
            return {"warnings": notes}
        member_ids = [member["job_id"] for member in group["members"] if member["job_id"]]
        if not member_ids or (current and current not in member_ids):
            return {}
        summaries = plan.setdefault("jury_summaries", {})
        settled_for = plan.setdefault("jury_summary_members", {})
        fields = summaries.get(task_id)
        previous = None
        known = settled_for.get(task_id)
        # Plans saved before fix22 have no member sets: only a continuation or replacement is newer there.
        newer = known != member_ids if known is not None else bool(
            finishing and (finishing.get("continued_from") or finishing.get("jury_replacement_for")))
        if fields is not None and newer:
            # A newer member report (a continuation or a replacement) arrived after the jury settled.
            previous, fields = fields, None
        warning = ""
        if fields is None:
            for job_id in member_ids:
                if job_id != current:
                    other = jobstore.read_job(deps.data_dir, job_id)
                    if other and deps.effective_status(other) == "running":
                        return {}
            collected = jury.collect(deps.data_dir, group, finishing=finishing)
            if not collected["done"]:
                return {}
            fields = {"jury_summary": "orchestrator"}
            total_chars = collected["total_chars"]
            usable = [m["path"] for m in collected["members"] if m["usable"]]
            for member in group["members"]:
                if member["job_id"]:
                    continue
                path = jury.self_report_path(deps.data_dir, group["group_id"], member["member"])
                report = jury.read_self_report(path)
                if not report:
                    fields["jury_summary_reason"] = jury.SELF_REPORT_MISSING
                    break
                total_chars += len(report)
                usable.append(str(path))
            if "jury_summary_reason" not in fields and len(usable) < jury.MIN_USABLE:
                fields = _degraded_fields(group, collected, usable)
            elif "jury_summary_reason" not in fields and total_chars > jury.SUMMARY_THRESHOLD_CHARS:
                inputs = jobstore.job_dir(deps.data_dir, group["group_id"]).resolve() / "inputs"
                raw = jury.summary_task(group, inputs)
                source = next(t for t in plan["raw_tasks"] if t["id"] == task_id)
                brief, _, _ = briefs.parse_task(source)
                raw["needs"].extend(sorted(brief.needs & {"private_data", "session_tools"}))
                summary, _, _ = briefs.parse_task(raw)
                decision, quotas = _route_followup(summary, deps, plan["orchestrator"], summary=True,
                                                   finishing=finishing["agent"] if finishing else "")
                # The job itself records ownership in case publishing the plan failed.
                # A restarted jury never takes over the summary of an older member set.
                started = next((job["job_id"] for job in deps.list_jobs(deps.data_dir)
                                if job.get("jury_summary_for") == group["group_id"]
                                and job.get("jury_summary_members", None if previous else member_ids)
                                == member_ids
                                and job.get("job_id") != (previous or {}).get("jury_summary_job_id")), None)
                if started:
                    fields = {"jury_summary_job_id": started}
                elif decision.lane is None:
                    warning = f"JURY_SUMMARY_NO_LANE: {decision.reason}"
                else:
                    spec = _job_spec(summary, decision, plan, _Workspace(summary.cwd),
                                     briefs.render(summary), quotas)
                    spec["jury_summary_for"] = group["group_id"]
                    spec["jury_summary_members"] = member_ids
                    try:
                        fields = {"jury_summary_job_id": await deps.start_job(spec)}
                    except Exception as exc:
                        warning = f"JURY_SUMMARY_START_FAILED: {exc}"
                if warning:
                    fields = {"jury_summary": "failed", "jury_summary_error": warning}
            summaries[task_id] = fields
            settled_for[task_id] = member_ids
            deps.persist_plan(deps.data_dir, plan)
        # Members that pointed at an older summary lose those fields.
        cleared = {key: None for key in JURY_FIELDS if key not in fields} if previous is not None else {}
        for job_id in member_ids:
            if job_id != current:
                deps.update_job(deps.data_dir, job_id, {**fields, **cleared})
    warnings = notes + ([warning] if warning else [])
    old = (previous or {}).get("jury_summary_job_id")
    if old and old != fields.get("jury_summary_job_id"):
        note = f"JURY_SUMMARY_SUPERSEDED: {old} summarized older member reports"
        if deps.cancel_job is not None:
            try:
                deps.cancel_job(old)
                note += "; cancelled if it was still running"
            except Exception as exc:
                note += f"; cancel failed: {exc}"
        warnings.append(note)
    return {**fields, **({"warnings": warnings} if warnings else {})}


JURY_FIELDS = ("jury_summary", "jury_summary_job_id", "jury_summary_reason", "jury_summary_error",
               "jury_degraded")


def _degraded_fields(group: dict, collected: dict, usable: list[str]) -> dict:
    """Fewer than two usable reports: no summary job; name the failed members and the usable report."""
    failed = [dict(entry) for slot in group["members"] for entry in slot.get("failed", ())]
    failed += [{"job_id": m["job_id"], "error": m["error"]} for m in collected["members"] if not m["usable"]]
    listed = "; ".join(f"{f['job_id']} ({f['error']})" for f in failed) or "none"
    read = f"read {usable[0]}" if usable else "no usable report"
    return {"jury_summary": "degraded",
            "jury_summary_error": f"{jury.DEGRADED}: {len(usable)} usable report(s), no summary; "
                                  f"failed members: {listed}; {read}",
            "jury_degraded": {"failed": failed, "usable_reports": usable}}


def _continuation_progress(record: dict, deps: Deps) -> tuple[list[str], str]:
    if not record.get("worktree"):
        result = record.get("result") or jobstore.read_result(deps.data_dir, record["job_id"]) or {}
        return (result.get("files_changed") or {}).get("files", []), record.get("diff_stat") or ""

    tree = Path(record["worktree"])
    if worktrees.git(["symbolic-ref", "--short", "HEAD"], tree).strip() != record["branch"]:
        raise ValueError(f"{tree} is not on {record['branch']}")
    base = record["base"]
    tracked = worktrees.git(["diff", "--name-only", "--no-renames", "-z", base, "--"], tree)
    untracked = worktrees.git(["ls-files", "--others", "--exclude-standard", "-z"], tree)
    stat = worktrees.git(["diff", "--stat", "--no-color", base, "--"], tree)
    if untracked:
        count = untracked.count("\0")
        stat += f" {count} untracked {'file' if count == 1 else 'files'}\n"
    return sorted(set((tracked + untracked).split("\0")[:-1])), stat


def _earlier_attempts(record: dict, deps: Deps) -> list[dict]:
    key = ("plan_id", "task_id", "member")
    earlier = [job for job in deps.list_jobs(deps.data_dir)
               if all(job.get(k) == record.get(k) for k in key)
               and (job.get("started_at") or 0) < record["started_at"]
               and deps.effective_status(job) in jobstore.TERMINAL]
    return sorted(earlier, key=lambda job: job.get("started_at") or 0)


async def continue_job(job_id: str, deps: Deps, *, to: str = "auto", note: str = "",
                       finishing: dict | None = None, from_review: str = "") -> dict:
    try:
        folder = jobstore.job_dir(deps.data_dir, job_id)
    except ValueError:
        return _error("UNKNOWN_JOB_ID", job_id=job_id)
    record = jobstore.read_job(deps.data_dir, job_id)
    if record is None:
        return _error("UNKNOWN_JOB_ID", job_id=job_id)
    if not record.get("plan_id"):
        return _error("NOT_DISPATCH_JOB")
    if to != "auto" and to not in deps.manifest["departments"]:
        return _error("UNKNOWN_DEPARTMENT", department=to)

    chain = [job_id]
    while True:
        current = chain[-1]
        async with _state_lock(jobstore.job_dir(deps.data_dir, current) / ".continue.lock"):
            record = jobstore.read_job(deps.data_dir, current)
            if record is None:
                return _error("UNKNOWN_JOB_ID", job_id=current)
            if record.get("continued_by"):
                if finishing is not None:
                    return _error("JOB_ALREADY_CONTINUED", continued_by=record["continued_by"])
                path, latest = [], record
                while latest and latest.get("continued_by") and latest["continued_by"] not in chain + path:
                    path.append(latest["continued_by"])
                    latest = jobstore.read_job(deps.data_dir, path[-1])
                newest = (path or [current])[-1]
                if latest is None:
                    why = f"{newest} has no job record"
                elif latest.get("continued_by"):
                    why = f"the continuation chain loops back at {latest['continued_by']}"
                elif deps.effective_status(latest) == "running":
                    why = f"{newest} is still running; wait for it or cancel it, then call continue_job again"
                else:
                    chain.extend(path)
                    continue
                return _error("JOB_ALREADY_CONTINUED", continued_by=record["continued_by"],
                              latest=newest, hint=why)
            result = await _continue_locked(current, record, deps, to, note, finishing, from_review)
        if result.get("ok") and len(chain) > 1:
            result["followed_chain"] = " -> ".join(chain)
        return result


async def _continue_locked(job_id: str, record: dict, deps: Deps, to: str, note: str,
                           finishing: dict | None, from_review: str) -> dict:
    if finishing is None and deps.effective_status(record) == "running":
        return _error("JOB_RUNNING")
    if finishing:
        record = {**record, **finishing}
    plan = _started_plan(record["plan_id"], deps)
    raw = next((task for task in plan.get("raw_tasks", ()) if task["id"] == record["task_id"]), {})
    needs = record.get("needs", raw.get("needs"))
    size = record.get("size", raw.get("size"))
    orchestrator = record.get("orchestrator", plan.get("orchestrator"))
    if needs is None or size is None or orchestrator not in deps.manifest["self"]:
        return _error("CONTINUATION_TASK_UNAVAILABLE")
    pinned = record.get("pinned_department", "") if to == "auto" else to
    task, problems, _ = briefs.parse_task({
        "id": record["task_id"], "goal": raw.get("goal") or record["task_id"],
        "inputs": [], "needs": needs, "size": size, "output": raw.get("output") or "Finish the brief.",
        "done": record.get("done") or "Finish the brief.", "cwd": record["cwd"],
        "owned_paths": record.get("owned_paths", []), "pin": pinned,
    })
    if problems:
        return _error("CONTINUATION_TASK_UNAVAILABLE", problems=problems)
    quota_error = transfer.auto_continue_reason(record, []) == "quota"
    urgent = record.get("urgent", plan.get("urgent", False))
    if finishing and pinned and quota_error and pinned == record["agent"]:
        return _skipped(record, pinned, "out of quota", deps)
    if finishing and pinned and pinned in deps.cooldowns():
        return _skipped(record, pinned, "cooling down", deps)
    stay = to == "auto" and not pinned and not quota_error and not finishing
    decision = None
    if stay:
        task.pin = record["agent"]
        decision, quotas = _route_followup(task, deps, orchestrator, urgent=urgent)
        task.pin = ""
        if decision.lane is None:
            decision = None
    if decision is None:
        task.pin = pinned
        decision, quotas = _route_followup(task, deps, orchestrator, urgent=urgent,
                                           exclude=record["agent"] if to == "auto" and not pinned and (
                                               quota_error or finishing) else "",
                                           finishing=record["agent"] if finishing else "")
    if finishing and pinned and decision.lane is None and "blocked" in decision.reason:
        return _skipped(record, pinned, "blocked", deps)
    task.pin = pinned
    if error := _decision_error([decision]):
        return error
    blocked = decision.lane.department in {"codex", "antigravity"}
    if blocked and "private_data" in needs:
        # A task that carried private material never moves to Codex or Antigravity.
        return _error("PRIVATE_DATA", detail=secrets_guard.refusal("the original task had private_data"))
    reason = secrets_guard.find(note)
    if reason and blocked:
        return _error("PRIVATE_DATA", detail=secrets_guard.refusal(f"note: {reason}"))

    origin_id = record.get("original_brief_job_id", job_id)
    origin = jobstore.read_job(deps.data_dir, origin_id) or {}
    try:
        original = (jobstore.job_dir(deps.data_dir, origin_id) / "brief.md").read_text(encoding="utf-8")
        # Older dispatch jobs stored the department's runner instructions ahead of the task.
        if origin.get("prompt") and original.endswith("\n\n" + origin["prompt"]):
            original = origin["prompt"]
        events_path, _ = jobstore.output_paths(deps.data_dir, job_id)
        events = peek(record["agent"], events_path, lines=15)["events"]
        files, stat = await asyncio.to_thread(_continuation_progress, record, deps)
    except (*_GIT_ERRORS, ValueError) as exc:
        return _error("CONTINUATION_STATE_ERROR", detail=str(exc))
    review_files, warnings = [], []
    if from_review:
        review_files, issue = await asyncio.to_thread(_review_inputs, from_review, deps, warnings=warnings)
        if issue:
            return _error("BRIEF_INCOMPLETE", problems=[issue])
    prompt = transfer.continuation_brief(original, events, files, stat, note, review_files)
    workspace = _Workspace(record["cwd"], record.get("branch", ""), record.get("worktree", ""),
                           record.get("base", ""), record.get("dirty", False))
    spec = _job_spec(task, decision, {"plan_id": record["plan_id"], "orchestrator": orchestrator,
                                     "urgent": urgent}, workspace, prompt, quotas)
    spec.update(member=record.get("member", 0), timeout_seconds=record.get("timeout_seconds", 600),
                continued_from=job_id, original_brief_job_id=origin_id,
                continuation_note=note or "")
    if pinned:
        spec["pinned_department"] = pinned
    if record.get("fix_round"):
        spec["fix_round"] = record["fix_round"]
    if from_review or record.get("review_fixes"):
        spec["review_fixes"] = True
    if finishing:
        spec["auto_continued"] = True
    try:
        new_id = await deps.start_job(spec)
    except Exception as exc:
        return _error("START_JOB_FAILED", detail=str(exc))
    if finishing is None:
        deps.update_job(deps.data_dir, job_id, {"continued_by": new_id})
    return {"ok": True, "job_id": new_id, "lane": decision.lane.label, "model": decision.model,
            "branch": workspace.branch, **({"warnings": warnings} if warnings else {})}


AUTO_CONTINUE_LIMIT = 2


def _skipped(record: dict, pinned: str, why: str, deps: Deps) -> dict:
    until = ""
    try:
        data = json.loads((deps.data_dir / "cooldowns.json").read_text(encoding="utf-8"))
        stamp = max(float(v["until"]) for k, v in data.items()
                    if k == pinned or k.startswith(pinned + ":"))
        if stamp > deps.now():
            until = " until " + datetime.fromtimestamp(stamp).strftime("%H:%M")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {"ok": False, "error": "AUTO_CONTINUE_SKIPPED", "warning": (
        f'AUTO_CONTINUE_SKIPPED: pinned to {pinned}, which is {why}{until}; '
        f'call continue_job("{record["job_id"]}") when it is back, or pass another department in to')}


def _auto_continuations(record: dict, deps: Deps) -> int:
    """Count automatic continuations along the continued_from chain ending at this record."""
    by_id = {job.get("job_id"): job for job in deps.list_jobs(deps.data_dir)}
    count, seen, current = 0, set(), record
    while current and current.get("job_id") not in seen:
        seen.add(current.get("job_id"))
        count += bool(current.get("auto_continued"))
        current = by_id.get(current.get("continued_from"))
    return count


async def _continue_on_failure(record: dict, deps: Deps) -> dict:
    if not record.get("plan_id") or (record.get("checks") or {}).get("passed") is False:
        return {}
    if record.get("jury_replacement_for"):
        # A jury member gets one replacement; when that fails too the jury degrades instead.
        return {}
    reason = transfer.auto_continue_reason(record, _earlier_attempts(record, deps))
    if reason is None:
        return {}
    if deps.auto_continue == "ask":
        return {"continue_suggested": True}
    if _auto_continuations(record, deps) >= AUTO_CONTINUE_LIMIT:
        return {"warnings": [f"AUTO_CONTINUE_LIMIT: {AUTO_CONTINUE_LIMIT} automatic continuations "
                             "already made; use continue_job to go on"]}
    result = await continue_job(record["job_id"], deps, finishing=record)
    if result["ok"]:
        return {"continued_by": result["job_id"]}
    if result.get("warning"):
        return {"warnings": [result["warning"]]}
    return {"warnings": [f'AUTO_CONTINUE_FAILED: {result["error"]}']}


def _worktree_changes(record: dict, task: dict, deps: Deps) -> tuple[str, list[str]]:
    tree = Path(record["worktree"])
    if record.get("continued_from"):
        subject = briefs.first_sentence_subject(record.get("continuation_note") or "") or "continuation"
        message = f'task {record["task_id"]} (continued): {subject}'
    else:
        goal = task.get("goal") or record.get("goal") or record["task_id"]
        message = f'task {record["task_id"]}: {briefs.first_sentence_subject(goal)}'
    deps.commit_all(tree, message)
    base, branch = record["base"], record["branch"]
    changed = deps.changed_files(tree, base, branch)
    relative = Path(record["cwd"]).relative_to(tree)
    owned = []
    absolute = []
    for pattern in record["owned_paths"]:
        if not pattern:
            continue
        path = _owned_pattern(pattern)
        if path.is_absolute():
            absolute.append(path)
        elif not path.anchor:
            normalized = Path(os.path.normpath(relative / path))
            if ".." not in normalized.parts:
                owned.append(normalized.as_posix() if normalized.parts else "*")
    if absolute and task.get("cwd"):
        root = deps.repo_root(Path(task["cwd"]).resolve())
        if root is not None:
            for path in absolute:
                if path.is_relative_to(root):
                    owned.append(path.relative_to(root).as_posix() if path != root else "*")
    return deps.diff_stat(tree, base, branch), worktrees.outside_owned(changed, owned)


def _quota_key(record: dict, departments: dict) -> str | None:
    agent = record.get("agent")
    return record.get("quota_key") or departments.get(agent, {}).get("quota_key", agent)


async def _finalize_success(record: dict, deps: Deps, fields: dict) -> None:
    # Fills the caller's dict in place so a late failure cannot lose a started fix job.
    finished_at = record.get("finished_at") or deps.now()
    warnings = []
    fields.update(checks=None, branch=record.get("branch", ""), diff_stat="",
                  outside_owned=[], warnings=warnings)
    task = _job_task(record, deps)
    if record.get("worktree"):
        try:
            stat, outside = await asyncio.to_thread(_worktree_changes, record, task, deps)
            fields.update(diff_stat=stat, outside_owned=outside)
            if outside:
                warnings.append(f"outside owned paths: {', '.join(outside)}")
        except (*_GIT_ERRORS, ValueError) as exc:
            warnings.append(f"WORKTREE_FINALIZE_FAILED: {exc}")

    done = record.get("done")
    if done:
        try:
            result = await asyncio.to_thread(deps.run_done, done, Path(record["cwd"]))
        except _GIT_ERRORS as exc:
            warnings.append(f"CHECK_FAILED_TO_RUN: {exc}")
        else:
            fields["checks"] = asdict(result)
            if not (result.passed or record.get("fix_round") or record.get("fix_job_id")):
                try:
                    fix_id = await deps.fix_round(record, result.output_tail)
                    if fix_id is not None:
                        fields["fix_job_id"] = fix_id
                except Exception as exc:
                    warnings.append(f"FIX_ROUND_FAILED: {exc}")

    agent = record["agent"]
    if agent != "self":
        departments = deps.manifest["departments"]
        quota_key = _quota_key(record, departments)
        try:
            # A department with quota groups reports the group of the job's model.
            after = await (deps.refresh_quota(quota_key, model=record["model"]) if record.get("model")
                           else deps.refresh_quota(quota_key))
            delta_5h, delta_week = quota_delta(record.get("quota_before"), after)
            if delta_5h is not None or delta_week is not None:
                job = dict(record, quota_key=quota_key, finished_at=finished_at)
                others = [dict(other, quota_key=quota_key) for other in deps.list_jobs(deps.data_dir)
                          if _quota_key(other, departments) == quota_key
                          and deps.effective_status(other) != "lost"]
                share = overlap_share(job, others)
                size = record.get("size") or task.get("size") or "M"
                observation = (agent, record.get("model", ""), size, delta_5h, delta_week, share)
                if deps.observe_cost is not None:
                    await asyncio.to_thread(deps.observe_cost, *observation)
                else:
                    deps.costs.observe(*observation)
                    deps.costs.save(deps.data_dir / "costs.json")
        except Exception as exc:
            warnings.append(f"COST_OBSERVATION_FAILED: {exc}")


async def after_job(record: dict, deps: Deps) -> dict:
    fields: dict = {}
    # Nothing here may raise: the runner would replace the job's own error with a finalize failure.
    if (record.get("result") or {}).get("ok"):
        try:
            await _finalize_success(record, deps, fields)
        except Exception as exc:
            fields.setdefault("warnings", []).append(f"FINALIZE_FAILED: {type(exc).__name__}: {exc}")
    else:
        try:
            fields.update(await _continue_on_failure(record, deps))
        except Exception as exc:
            fields.setdefault("warnings", []).append(f"AUTO_CONTINUE_FAILED: {type(exc).__name__}: {exc}")

    if record.get("member"):
        successor = fields.get("continued_by") or fields.get("fix_job_id")
        try:
            kept = {} if successor else await _keep_earlier_report(record, deps)
        except Exception as exc:
            kept = {"warnings": [f"JURY_MEMBER_KEEP_FAILED: {type(exc).__name__}: {exc}"]}
        fields.setdefault("warnings", []).extend(kept.pop("warnings", []))
        fields.update(kept)
        try:
            replaced = {} if successor or kept else await _replace_failed_juror(record, deps)
        except Exception as exc:
            replaced = {"warnings": [f"JURY_REPLACEMENT_FAILED: {type(exc).__name__}: {exc}"]}
        fields.setdefault("warnings", []).extend(replaced.pop("warnings", []))
        if not fields["warnings"]:
            del fields["warnings"]
        fields.update(replaced)
        try:
            if successor:
                # The successor settles the jury once it finishes.
                await _replace_member(record["plan_id"], record["task_id"], record["job_id"],
                                      successor, deps)
                jury_fields = {}
            elif replaced.get("jury_replaced_by"):
                # The replacement settles the jury once it finishes.
                jury_fields = {}
            elif kept:
                # The jury goes on with the member's earlier report, not this continuation.
                jury_fields = await _finish_jury(record["plan_id"], record["task_id"], deps)
            else:
                jury_fields = await _finish_jury(record["plan_id"], record["task_id"], deps, record)
        except Exception as exc:
            jury_fields = {"warnings": [f"JURY_SUMMARY_FAILED: {exc}"]}
        if "warnings" in jury_fields:
            fields.setdefault("warnings", []).extend(jury_fields.pop("warnings"))
        fields.update(jury_fields)
    return fields
