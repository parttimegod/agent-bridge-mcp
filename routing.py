"""Pure lane routing (spec 6.3, 6.4, 6.7): no I/O, no clock."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from budget import LEVEL_RANK
from capabilities import Lane

_SESSION_OR_PRIVATE = frozenset({"session_tools", "private_data"})


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    needs: frozenset
    size: str
    writes: bool
    pin: str = ""
    jury: int = 0
    has_done_command: bool = False


@dataclass(frozen=True)
class QuotaView:
    level: str
    left_5h: float | None
    left_week: float | None
    pace: float | None
    used_5h_pct: float | None = None


@dataclass
class Decision:
    task_id: str
    member: int
    lane: Lane | None
    model: str
    effort: str
    cost_5h: float
    cost_week: float
    queued: bool
    reason: str
    warnings: list[str] = field(default_factory=list)
    brief_note: str = ""


@dataclass(frozen=True)
class RoutingConfig:
    save_5h_left: float = 0.15
    self_save_above_pct: float = 70.0
    unknown_left: float = 0.5


_UNKNOWN = QuotaView("unknown", None, None, None)


def route(tasks: list[TaskSpec], lanes: list[Lane], quotas: dict[str, QuotaView],
          running: dict[str, int],
          estimate: Callable[[str, str, str], tuple[float, float]], *, urgent: bool = False,
          cooldowns: frozenset = frozenset(),
          config: RoutingConfig = RoutingConfig()) -> list[Decision]:
    projected: dict[str, float] = {}
    assigned: dict[str, int] = {}
    out: list[Decision] = []

    for t in tasks:
        needs = set(t.needs) | ({"edit"} if t.writes else set())
        scored, dropped, restricted = _rank(t, needs, lanes, quotas, running, estimate, urgent,
                                            cooldowns, config, projected, assigned)
        jury_static = t.jury in (2, 3) and not t.writes and bool(needs & {"shell", "tests"})
        if not scored and not dropped and not jury_static:
            out.append(_none(t, "no lane has the needed capabilities"
                             + (f" for pin {t.pin}" if t.pin else "")
                             + f": {', '.join(sorted(needs)) or 'none'}"))
            continue
        warn_self = [f"self lane ranked last: Max level {restricted}; give legwork to departments or haiku/sonnet self workers, not your own model"] if restricted else []
        if not scored and not jury_static:
            out.append(_none(t, "no lane available: " + "; ".join(dropped), warn_self))
            continue

        # 5-6. pick
        notes: dict[int, tuple[str, str]] = {}  # pick index -> (warning, brief note)
        if t.jury in (2, 3):
            picks, fams = [], set()
            for s in scored:
                if s[1].family not in fams and len(picks) < t.jury:
                    fams.add(s[1].family)
                    picks.append(s)
            if len(picks) < t.jury and not t.writes:
                # Static review: other families that can read but lack shell/tests.
                reduced = needs - {"shell", "tests"}
                if reduced != needs:
                    extra, _, _ = _rank(t, reduced, lanes, quotas, running, estimate, urgent,
                                        cooldowns, config, projected, assigned)
                    for s in extra:
                        if s[1].family not in fams and len(picks) < t.jury:
                            fams.add(s[1].family)
                            lost = ", ".join(sorted(needs & {"shell", "tests"} - s[1].caps))
                            member = len(picks) + 1
                            picks.append(s)
                            notes[len(picks) - 1] = (
                                f"jury: member {member} ({s[1].department}) reviews without shell/tests: "
                                "no other family can run them",
                                f"You cannot run commands or tests in this lane ({lost} unavailable); "
                                "review by reading the files and the diff only, and say what you could not check.")
            if not picks:
                out.append(_none(t, "no lane available: " + "; ".join(dropped)
                                 if dropped else "no lane has the needed capabilities"
                                 + (f" for pin {t.pin}" if t.pin else "")
                                 + f": {', '.join(sorted(needs)) or 'none'}", warn_self))
                continue
            if len(picks) < t.jury:
                # Same-family fill: another lane, else the same lane at another model.
                used = {id(p[1]) for p in picks}
                for s in scored:
                    if len(picks) >= t.jury:
                        break
                    if id(s[1]) not in used:
                        used.add(id(s[1]))
                        picks.append(_fill_note(s, picks, notes))
                while scored and len(picks) < t.jury:
                    picks.append(_fill_note(_other_model(scored[0], t, picks, estimate), picks, notes))
            shortfall = len(picks) < t.jury
        else:
            picks, shortfall = scored[:1], False

        for i, (key, l, q, level, model, effort, c5, cw, full) in enumerate(picks):
            dept = l.department
            # recompute fullness: earlier jury members of the same dept already counted
            full = (0 if l.is_self else running.get(dept, 0)) + assigned.get(dept, 0) >= l.max_parallel
            projected[l.quota_key] = projected.get(l.quota_key, 0.0) + c5
            assigned[dept] = assigned.get(dept, 0) + 1
            warns = []
            miss = sorted((needs | set(t.needs)) & l.unverified)
            if miss:
                warns.append(f"unverified: {', '.join(miss)}")
            if t.has_done_command and "tests" not in l.caps:
                warns.append("the bridge runs done after the worker (this lane cannot run tests)")
            if full:
                warns.append(f"queued: waits for a free {dept} slot")
            warns += warn_self
            if i in notes:
                warns.append(notes[i][0])
            if shortfall:
                warns.append(f"jury: only {len(picks)} families available")
            pace_s = f"{q.pace:.2f}" if q.pace is not None else "n/a"
            reason = (f"{l.label} {model or 'default'}: level {level}, pace {pace_s}, "
                      f"~{c5 * 100:.0f}% of 5h")
            out.append(Decision(t.task_id, i + 1 if t.jury in (2, 3) else 0, l, model, effort,
                                c5, cw, full, reason, warns, notes[i][1] if i in notes else ""))
    return out


def _none(t: TaskSpec, reason: str, warnings: list[str] | None = None) -> Decision:
    return Decision(t.task_id, 0, None, "", "", 0.0, 0.0, False, reason, list(warnings or []))


def _fill_note(s, picks, notes):
    """Mark a same-family jury seat; the member number is its place in the jury."""
    member = len(picks) + 1
    first = next((i + 1 for i, p in enumerate(picks) if p[1].family == s[1].family), 1)
    notes[len(picks)] = (f"jury: member {member} is the same family as member {first}",
                         f"You are a second reviewer of the same family as member {first}: "
                         "look for what a first pass of that family would miss.")
    return s


def _other_model(s, t, picks, estimate):
    """The same lane at another model, when it has one; else unchanged."""
    l = s[1]
    taken = {p[4] for p in picks if p[1] is l}
    for size in ("M", "S", "L"):
        m = l.models.get(size, "")
        if m and m not in taken:
            c5, cw = estimate(l.cost_key, m, t.size)
            return s[:4] + (m, l.efforts.get(size, s[5]), c5, cw) + s[8:]
    return s


def _rank(t, needs, lanes, quotas, running, estimate, urgent, cooldowns, config, projected, assigned):
    """Steps 1-4: candidates for `needs`, dropped notes, self restriction, scored list."""
    cands = [l for l in lanes if needs <= l.caps and (not t.pin or l.department == t.pin)]
    kept, dropped, restricted = [], [], None
    for l in cands:
        q = quotas.get(l.quota_key, _UNKNOWN)
        level = q.level
        if l.is_self and q.used_5h_pct is not None and q.used_5h_pct > config.self_save_above_pct:
            level = "save"
        if level == "blocked":
            dropped.append(f"{l.label} blocked")
            continue
        if l.department in cooldowns:
            dropped.append(f"{l.department} cooling down")
            continue
        if l.is_self and level in ("unknown", "save") and not (needs & _SESSION_OR_PRIVATE):
            restricted = level
        kept.append((l, q, level))
    scored = []
    for l, q, level in kept:
        dept = l.department
        model = l.models.get(t.size, "")
        effort = l.efforts.get(t.size, "")
        c5, cw = estimate(l.cost_key, model, t.size)
        base = q.left_5h if q.left_5h is not None else config.unknown_left
        left5 = base - projected.get(l.quota_key, 0.0)
        rank = LEVEL_RANK[level]
        if left5 - c5 < config.save_5h_left:
            rank = max(rank, 3)
        n_run = 0 if l.is_self else running.get(dept, 0)
        full = n_run + assigned.get(dept, 0) >= l.max_parallel
        pace = q.pace or 0
        a = assigned.get(dept, 0)
        last = l.is_self and level in ("unknown", "save") and not (needs & _SESSION_OR_PRIVATE)
        if urgent:
            key = (full, last, 0 if rank <= 2 else 1, l.speed_class, rank, -pace, a, l.index)
        else:
            key = (full, last, rank, -pace, a, -(left5 - c5), l.index)
        scored.append((key, l, q, level, model, effort, c5, cw, full))
    scored.sort(key=lambda s: s[0])
    return scored, dropped, restricted
