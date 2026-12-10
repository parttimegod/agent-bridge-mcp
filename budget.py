"""Usage-budget module for agent-bridge: reads each department's 5-hour and weekly
limits and says how hard each may be leaned on (spend / normal / unknown / save / blocked).

Parsers and scoring are pure; readers take injectable runners and never raise.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

WINDOW_5H = 300
WINDOW_WEEK = 10080
STALE_SECONDS = 900

DEFAULT_BUDGET = {
    "blocked_left": 0.02,
    "spend_weekly_hours": 24,
    "spend_weekly_left": 0.20,
    "save_5h_left": 0.15,
    "save_5h_min_minutes": 30,
    "spend_pace": 1.5,
    "spend_min_left": 0.15,
    "save_pace": 0.7,
    "save_min_time_fraction": 0.15,
    "pace_floor": 0.02,
}
DEFAULT_TIERS = {"top": "gemini-4-argon-high", "strong": "", "standard": "gemini-4-hydrogen-high"}
DEFAULT_GROUPS = {"argon": "argon", "hydrogen": "gemini", "neon": "gemini", "flash": "gemini",
                  "claude": "third_party", "gpt": "third_party"}
LEVEL_RANK = {"spend": 0, "normal": 1, "unknown": 2, "save": 3, "blocked": 4}
USABLE = ("normal", "spend", "unknown")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


# ----------------------------------------------------------------- helpers

def _bucket(department, group, id_, label, window, left, resets_at, blocked=False):
    return {"department": department, "group": group, "id": id_, "label": label,
            "window_minutes": window, "left": max(0.0, min(1.0, float(left))),
            "resets_at": resets_at, "blocked_by_provider": bool(blocked)}


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso_epoch(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "other"


def _json_obj(text):
    """Parse a JSON object from CLI output, tolerating leading/trailing noise."""
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


# ----------------------------------------------------------------- parsers

def _antigravity_group(name):
    low = str(name).lower()
    if "argon" in low:
        return "argon"
    if "claude" in low or "gpt" in low:
        return "third_party"
    if "gemini" in low:
        return "gemini"
    return _slug(name)


def parse_antigravity(payload) -> list:
    try:
        if isinstance(payload, str):
            payload = _json_obj(payload)
        groups = payload["command"]["data"]["groups"]
        out = []
        for grp in groups:
            gname = _antigravity_group(grp.get("name", ""))
            for b in grp.get("buckets") or []:
                window = {"weekly": WINDOW_WEEK, "5h": WINDOW_5H}.get(str(b.get("window", "")).lower())
                left = _num(b.get("remaining_fraction"))
                if window is None or left is None:
                    continue
                out.append(_bucket("antigravity", gname, str(b.get("id") or f"{gname}-{b.get('window')}"),
                                   str(b.get("name") or b.get("id") or ""), window, left,
                                   _iso_epoch(b.get("reset_time"))))
        return out
    except Exception:
        return []


def parse_codex(result) -> list:
    try:
        limits = result["rateLimits"]
        allowed = None
        for src in (result, limits):
            if isinstance(src, dict) and isinstance(src.get("ordinaryUsageAllowed"), bool):
                allowed = src["ordinaryUsageAllowed"] if allowed is None else (allowed and src["ordinaryUsageAllowed"])
        out, used = [], []
        for key, default_window, id_, label in (("primary", WINDOW_5H, "codex-5h", "5-hour limit"),
                                                ("secondary", WINDOW_WEEK, "codex-weekly", "Weekly limit")):
            item = limits.get(key)
            if not isinstance(item, dict):
                continue
            pct = _num(item.get("usedPercent"))
            if pct is None:
                continue
            window = _num(item.get("windowDurationMins"))
            window = int(window) if window and window > 0 else default_window
            resets = _num(item.get("resetsAt"))
            out.append(_bucket("codex", None, id_, label, window, 1 - pct / 100, resets))
            used.append(pct)
        if allowed is False and out:
            out[used.index(max(used))]["blocked_by_provider"] = True
        return out
    except Exception:
        return []


_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_RESET_RE = re.compile(
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})\s*,?\s*(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]m)\s*(?:\((?P<tz>[^)]+)\))?", re.I)


def _zone(name):
    if not name:
        return None
    name = name.strip()
    if name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def _parse_reset_text(text, now):
    try:
        m = _RESET_RE.search(text or "")
        if not m:
            return None
        hour, minute = int(m["h"]), int(m["m"] or 0)
        if not (1 <= hour <= 12 and minute < 60):
            return None
        hour = hour % 12 + (12 if m["ap"].lower() == "pm" else 0)
        zone = _zone(m["tz"])  # None -> machine's local zone

        def stamp(dt):
            return dt.replace(tzinfo=zone).timestamp() if zone else dt.timestamp()

        if m["mon"]:
            month = _MONTHS.get(m["mon"][:3].lower())
            if not month:
                return None
            day = int(m["day"])
            best = None
            for year in (*range(datetime.fromtimestamp(now, zone).year - 1,
                                datetime.fromtimestamp(now, zone).year + 2),):
                try:
                    ts = stamp(datetime(year, month, day, hour, minute))
                except ValueError:
                    continue
                if ts >= now and (best is None or ts < best):
                    best = ts
            return best
        base = datetime.fromtimestamp(now, zone).replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=None)
        ts = stamp(base)
        return ts if ts >= now else stamp(base + timedelta(days=1))
    except Exception:
        return None


_SESSION_RE = re.compile(r"Current session\s*:\s*(\d+(?:\.\d+)?)\s*%\s*used(?:\s*[·•\-–|]\s*resets?\s+(.*))?", re.I)
_WEEK_RE = re.compile(r"Current week\s*\(([^)]*)\)\s*:\s*(\d+(?:\.\d+)?)\s*%\s*used(?:\s*[·•\-–|]\s*resets?\s+(.*))?", re.I)


def parse_claude_usage(text, now) -> list:
    try:
        out = []
        for line in str(text).splitlines():
            m = _SESSION_RE.search(line)
            if m:
                out.append(_bucket("claude", None, "claude-5h", "Current session", WINDOW_5H,
                                   1 - float(m[1]) / 100, _parse_reset_text(m[2], now)))
                continue
            m = _WEEK_RE.search(line)
            if m:
                scope = m[1].strip().lower()
                main = scope.startswith("all")
                group = None if main else _slug(re.sub(r"\bmodels?\b", "", scope))
                out.append(_bucket("claude", group, "claude-week" + ("" if main else f"-{group}"),
                                   f"Current week ({m[1].strip()})", WINDOW_WEEK,
                                   1 - float(m[2]) / 100, _parse_reset_text(m[3], now)))
        return out
    except Exception:
        return []


def own_usage_windows(data):
    """The windows list from a bare list, or from get_usage output (plan.windows / windows); else None."""
    if isinstance(data, dict):
        plan = data.get("plan")
        data = plan.get("windows") if isinstance(plan, dict) and "windows" in plan else data.get("windows")
    return data if isinstance(data, list) else None


def parse_own_usage(text) -> list:
    try:
        data = json.loads(text) if isinstance(text, str) else text
        data = own_usage_windows(data)
        out = []
        for item in data:
            label = str(item.get("label", ""))
            low = label.lower()
            pct = _num(item.get("percentUsed"))
            if pct is None:
                continue
            resets = _iso_epoch(item.get("resetsAt"))
            if "5-hour" in low or "5 hour" in low:
                out.append(_bucket("max", None, "max-5h", label, WINDOW_5H, 1 - pct / 100, resets))
            elif "weekly" in low:
                rest = re.sub(r"weekly|\bmodels?\b|[·•:\-–|()]", " ", low).split()
                main = not rest or rest == ["all"]
                group = None if main else " ".join(rest)
                out.append(_bucket("max", group, "max-week" + ("" if main else f"-{_slug(group)}"),
                                   label, WINDOW_WEEK, 1 - pct / 100, resets))
        return out
    except Exception:
        return []


# ----------------------------------------------------------------- scoring

def _cfg(config):
    merged = dict(DEFAULT_BUDGET)
    extra = (config or {}).get("budget")
    if isinstance(extra, dict):
        merged.update({k: v for k, v in extra.items() if k in DEFAULT_BUDGET and _num(v) is not None})
    return merged


def score_bucket(bucket, now, cfg=None) -> dict:
    cfg = {**DEFAULT_BUDGET, **(cfg or {})}
    left = bucket["left"]
    window = bucket["window_minutes"] * 60
    resets = bucket.get("resets_at")
    time_left = resets - now if resets is not None and resets > now else None
    pace = left / max(time_left / window, cfg["pace_floor"]) if time_left else None
    weekly = bucket["window_minutes"] == WINDOW_WEEK
    if left <= cfg["blocked_left"] or bucket.get("blocked_by_provider"):
        level = "blocked"
    elif weekly and time_left is not None and time_left <= cfg["spend_weekly_hours"] * 3600 \
            and left >= cfg["spend_weekly_left"]:
        level = "spend"
    elif bucket["window_minutes"] == WINDOW_5H and left < cfg["save_5h_left"] \
            and time_left is not None and time_left > cfg["save_5h_min_minutes"] * 60:
        level = "save"
    elif pace is not None and pace >= cfg["spend_pace"] and left >= cfg["spend_min_left"]:
        level = "spend"
    elif pace is not None and pace < cfg["save_pace"] and time_left / window > cfg["save_min_time_fraction"]:
        level = "save"
    else:
        level = "normal"
    scored = dict(bucket, level=level, pace=None if pace is None else round(pace, 3),
                  time_left=time_left)
    if weekly:
        scored["use_up_pct_per_hour"] = round(left * 100 / (time_left / 3600), 2) if time_left else None
    return scored


def _eval_main(main):
    """-> (level, until) for a list of scored main buckets."""
    blocked = [b for b in main if b["level"] == "blocked"]
    if blocked:
        resets = [b["resets_at"] for b in blocked if b.get("resets_at") is not None]
        return "blocked", max(resets) if resets else None
    for b in main:
        if b["window_minutes"] == WINDOW_5H and b["level"] == "save":
            return "save", b.get("resets_at")
    for b in main:
        if b["window_minutes"] == WINDOW_WEEK:
            return b["level"], None
    return (main[0]["level"] if main else "normal"), None


def _best(levels):
    return min(levels, key=lambda lv: LEVEL_RANK[lv]) if levels else "unknown"


def model_group(model, groups=None):
    """The quota group a model draws on (None when it has none); groups maps a name part to a group."""
    return _model_group(model, groups or DEFAULT_GROUPS)


def _model_group(model, groups):
    low = str(model or "").lower()
    if not low:
        return None
    for needle, group in groups.items():
        if needle.lower() in low:
            return group
    return None


def pick_antigravity(group_levels, config, available=None) -> dict:
    """available: the model ids the installed CLI accepts (None when unknown).
    A tier whose model the CLI does not offer is skipped, so the pick never names a rejected model."""
    tiers = {**DEFAULT_TIERS, **((config or {}).get("antigravity_tiers") or {})}
    groups = (config or {}).get("antigravity_groups") or DEFAULT_GROUPS

    def level(model):
        g = _model_group(model, groups)
        return None if g is None else group_levels.get(g, "unknown")

    def usable(model):
        lv = level(model)
        return lv is None or lv in USABLE

    top, strong, std = tiers["top"], tiers["strong"], tiers["standard"]
    offered = [str(m) for m in available or () if m]
    if offered:  # an empty list says as little as None
        top, strong, std = (m if m in offered else "" for m in (top, strong, std))
        spare = next((m for m in offered if m.startswith("gemini")), offered[0])
        std = std or strong or top or spare
        top = top or strong or std
    if usable(top):
        head = top
    elif strong and usable(strong):
        head = strong
    elif level(top) != "blocked":
        head = top
    else:
        head = std
    single = top if level(std) == "blocked" else std
    return {"strong": head, "team_head": head, "single": single, "team_worker": std}


def _fmt_dur(seconds):
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {rem // 60}m"
    return f"{rem // 60}m"


def _clock(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _iso(ts):
    return None if ts is None else datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _why(main, now):
    parts = []
    for b in main:
        pct = round(b["left"] * 100)
        if b["window_minutes"] == WINDOW_5H:
            parts.append(f"5h {pct}% left" + (f" until {_clock(b['resets_at'])}" if b.get("resets_at") else ""))
        else:
            s = f"weekly {pct}% left"
            if b["time_left"] is not None:
                s += f", resets in {_fmt_dur(b['time_left'])}"
            if b["pace"] is not None:
                s += f", pace {b['pace']:.2f}"
            parts.append(s)
    return "; ".join(parts) or "no limit data"


def _weekly_pace(main):
    for b in main:
        if b["window_minutes"] == WINDOW_WEEK and b["pace"] is not None:
            return b["pace"]
    return None


def _fresh(snapshot, now):
    return (isinstance(snapshot, dict) and snapshot.get("ok") and snapshot.get("buckets")
            and _num(snapshot.get("read_at")) is not None and now - snapshot["read_at"] <= STALE_SECONDS)


def _unknown(why):
    return {"level": "unknown", "until": None, "why": why, "buckets": [], "_pace": None}


def _department(name, buckets, now, cfg, config, agy_models=None):
    scored = [score_bucket(b, now, cfg) for b in buckets]
    if name == "antigravity":
        by_group: dict[str, list] = {}
        for b in scored:
            by_group.setdefault(b["group"] or "other", []).append(b)
        evals = {g: _eval_main(bs) for g, bs in by_group.items()}
        group_levels = {g: lv for g, (lv, _) in evals.items()}
        tiers = {**DEFAULT_TIERS, **((config or {}).get("antigravity_tiers") or {})}
        std_group = _model_group(tiers["standard"], (config or {}).get("antigravity_groups") or DEFAULT_GROUPS)
        if std_group in evals and evals[std_group][0] != "blocked":
            rep = std_group
        else:
            others = [g for g in evals if g != std_group]
            rep = min(others, key=lambda g: LEVEL_RANK[evals[g][0]]) if others else std_group
            if rep is None or (std_group in evals and evals[rep][0] == "blocked"):
                rep = std_group if std_group in evals else rep
        level, until = evals[rep]
        out = {"level": level, "until": _iso(until), "why": f"{rep}: {_why(by_group[rep], now)}",
               "buckets": scored, "groups": group_levels,
               "model_groups": dict((config or {}).get("antigravity_groups") or DEFAULT_GROUPS),
               "pick": pick_antigravity(group_levels, config, agy_models), "_pace": _weekly_pace(by_group[rep])}
        return out
    main = [b for b in scored if b["group"] is None]
    level, until = _eval_main(main)
    out = {"level": level, "until": _iso(until), "why": _why(main, now), "buckets": scored,
           "_pace": _weekly_pace(main)}
    models = {b["group"]: b["level"] for b in scored if b["group"] is not None}
    if name == "max" or models:
        out["models"] = models
    return out


def build_report(snapshots, own_buckets, now, config, agy_models=None) -> dict:
    """agy_models: model ids the Antigravity CLI accepts (None when unknown); picks skip the others."""
    cfg = _cfg(config)
    snapshots = snapshots or {}
    deps = {}
    for name in ("codex", "antigravity", "claude"):
        snap = snapshots.get(name)
        if _fresh(snap, now):
            try:
                deps[name] = _department(name, snap["buckets"], now, cfg, config, agy_models)
                continue
            except Exception as exc:  # malformed stored data must not break the report
                deps[name] = _unknown(f"unreadable data: {type(exc).__name__}")
                continue
        if isinstance(snap, dict) and snap.get("error"):
            deps[name] = _unknown(f"read failed: {snap['error']}")
        elif isinstance(snap, dict) and snap.get("ok"):
            deps[name] = _unknown("data older than 15 minutes or empty")
        else:
            deps[name] = _unknown("no data")
        if name == "antigravity":
            deps[name]["groups"] = {}
            deps[name]["pick"] = pick_antigravity({}, config, agy_models)
    if own_buckets:
        deps["max"] = _department("max", own_buckets, now, cfg, config)
    order = sorted(deps, key=lambda n: (LEVEL_RANK[deps[n]["level"]],
                                        -(deps[n]["_pace"] if deps[n]["_pace"] is not None else -1)))
    for d in deps.values():
        d.pop("_pace", None)
    return {"at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            "order": order, "departments": deps}


# ----------------------------------------------------------------- readers

def _fail(msg):
    return {"ok": False, "error": str(msg)[:200]}


def _run_tree(argv, kill=None, **kw):
    """subprocess.run lookalike that, on timeout, kills the whole process tree before giving up."""
    timeout = kw.pop("timeout", None)
    kw.pop("capture_output", None)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            (kill or (lambda p: p.kill()))(proc)
        except Exception:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
    except BaseException:
        proc.kill()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, "")


def _run_cli(argv, env, cwd, timeout, runner, kill=None):
    if runner is None:
        runner = lambda a, **k: _run_tree(a, kill, **k)
    kwargs = dict(capture_output=True, text=True, encoding="utf-8", errors="replace",
                  timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    if cwd:
        kwargs["cwd"] = str(cwd)
    if _NO_WINDOW:
        kwargs["creationflags"] = _NO_WINDOW
    return runner(argv, **kwargs)


def read_antigravity(cmd, env, timeout=20, runner=None, clock=time.time, kill=None) -> dict:
    try:
        proc = _run_cli([*cmd, "-p", "/quota", "--output-format", "json"], env, None, timeout, runner, kill)
        payload = _json_obj(proc.stdout)
        if payload is None:
            return _fail(f"no JSON from agy (exit {proc.returncode})")
        buckets = parse_antigravity(payload)
        return {"ok": True, "buckets": buckets, "read_at": clock()} if buckets else _fail("no quota buckets in agy output")
    except subprocess.TimeoutExpired:
        return _fail(f"agy timed out after {timeout}s")
    except Exception as exc:
        return _fail(f"{type(exc).__name__}: {exc}")


def read_claude(cmd, env, cwd, timeout=20, runner=None, clock=time.time, kill=None) -> dict:
    try:
        proc = _run_cli([*cmd, "-p", "/usage", "--output-format", "json"], env, cwd, timeout, runner, kill)
        payload = _json_obj(proc.stdout)
        if payload is None:
            return _fail(f"no JSON from claude (exit {proc.returncode})")
        now = clock()
        buckets = parse_claude_usage(payload.get("result", ""), now)
        return {"ok": True, "buckets": buckets, "read_at": now} if buckets else _fail("no usage lines in claude output")
    except subprocess.TimeoutExpired:
        return _fail(f"claude timed out after {timeout}s")
    except Exception as exc:
        return _fail(f"{type(exc).__name__}: {exc}")


_CODEX_LINES = (
    {"id": 1, "method": "initialize",
     "params": {"clientInfo": {"name": "agent-bridge", "title": "agent-bridge", "version": "0.4"}}},
    {"method": "initialized"},
    {"id": 2, "method": "account/rateLimits/read"},
)


def read_codex(cmd, env, timeout=10, popen=subprocess.Popen, kill=None, clock=time.time) -> dict:
    proc = None
    try:
        kwargs = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                      text=True, encoding="utf-8", errors="replace", env=env)
        if _NO_WINDOW:
            kwargs["creationflags"] = _NO_WINDOW
        proc = popen([*cmd, "app-server", "--disable", "plugins"], **kwargs)
        lines: queue.Queue = queue.Queue()

        def pump():
            try:
                for line in iter(proc.stdout.readline, ""):
                    lines.put(line)
            except Exception:
                pass
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        proc.stdin.write("".join(json.dumps(m) + "\n" for m in _CODEX_LINES))
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return _fail(f"codex timed out after {timeout}s")
            if line is None:
                return _fail("codex exited before answering")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict) or msg.get("id") != 2:
                continue
            if msg.get("error"):
                return _fail(f"codex error: {msg['error']}")
            buckets = parse_codex(msg.get("result"))
            return {"ok": True, "buckets": buckets, "read_at": clock()} if buckets else _fail("no rate limits in codex answer")
    except Exception as exc:
        return _fail(f"{type(exc).__name__}: {exc}")
    finally:
        if proc is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                (kill or (lambda p: p.kill()))(proc)
            except Exception:
                pass


# ----------------------------------------------------------------- snapshot store

_LOCK = threading.Lock()
_INFLIGHT: set[tuple[str, str]] = set()


def _load_raw(state_path):
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    deadline = time.monotonic() + 1.0
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def refresh(readers, state_path, history_path, now, cache_seconds=120, force=False, only=None) -> dict:
    """Read the departments that are due, in parallel. _LOCK guards only the state file and the in-flight
    set, never a reader call: one read per department at a time (a caller that finds one running skips that
    department), and each finished read is saved on its own, even if the caller stopped waiting."""
    with _LOCK:
        state = _load_raw(state_path)
        due = []
        for n in readers:
            if only is not None and n not in only:
                continue
            key = (str(state_path), n)
            if key in _INFLIGHT:
                continue
            entry = state.get(n)
            checked = _num(entry.get("checked_at", entry.get("read_at"))) if isinstance(entry, dict) else None
            if force or checked is None or now - checked > cache_seconds:
                due.append(n)
                _INFLIGHT.add(key)
    if not due:
        return state

    def run(name):
        try:
            try:
                res = readers[name]()
                res = res if isinstance(res, dict) else _fail("reader returned no result")
            except Exception as exc:
                res = _fail(f"{type(exc).__name__}: {exc}")
            _save_read(state_path, history_path, name, res, now)
        except Exception:
            pass
        finally:
            with _LOCK:
                _INFLIGHT.discard((str(state_path), name))

    with ThreadPoolExecutor(max_workers=len(due)) as pool:
        list(pool.map(run, due))
    with _LOCK:
        return _load_raw(state_path)


def _save_read(state_path, history_path, name, res, now):
    with _LOCK:
        state = _load_raw(state_path)
        prev = state.get(name)
        if res.get("ok"):
            state[name] = {**res, "read_at": now, "checked_at": now}
        elif isinstance(prev, dict) and prev.get("ok") and _num(prev.get("read_at")) is not None                 and now - prev["read_at"] < STALE_SECONDS:
            state[name] = {**prev, "error": res.get("error", "failed"), "checked_at": now}
        else:
            state[name] = {"ok": False, "error": res.get("error", "failed"), "checked_at": now}
        _atomic_write(state_path, state)
        try:
            Path(history_path).parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"at": now, "department": name, **{k: v for k, v in res.items() if k != "read_at"}})
            with open(history_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def _expired_blocked_bucket(b, now) -> bool:
    if not isinstance(b, dict):
        return False
    left, resets = _num(b.get("left")), _num(b.get("resets_at"))
    return resets is not None and resets <= now and bool(
        b.get("blocked_by_provider") or (left is not None and left <= DEFAULT_BUDGET["blocked_left"]))


def expired_blocked(entry, now) -> bool:
    """True when a stored snapshot has a blocked bucket whose reset time has passed: that bucket is stale."""
    if not isinstance(entry, dict):
        return False
    return any(_expired_blocked_bucket(b, now) for b in (entry.get("buckets") or []))


def load_state(state_path, now, max_age_seconds=900) -> dict:
    out = {}
    for name, entry in _load_raw(state_path).items():
        if isinstance(entry, dict) and entry.get("ok") and _num(entry.get("read_at")) is not None \
                and now - entry["read_at"] <= max_age_seconds:
            kept = [b for b in entry.get("buckets") or [] if not _expired_blocked_bucket(b, now)]
            if len(kept) != len(entry.get("buckets") or []):
                if not kept:
                    continue  # nothing left to judge: the department reads as unknown until refreshed
                entry = dict(entry, buckets=kept)
            out[name] = entry
    return out


# ----------------------------------------------------------------- human output

def format_table(report) -> str:
    deps = report.get("departments", {})
    rows = [("DEPARTMENT", "LEVEL", "UNTIL", "WHY")]
    for name in report.get("order", []):
        d = deps[name]
        until = (d.get("until") or "")[11:16]
        rows.append((name, d["level"], until, d["why"]))
    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = [f"Budget at {report.get('at', '')}   order: {' > '.join(report.get('order', []))}"]
    for r in rows:
        lines.append("  ".join(r[i].ljust(widths[i]) for i in range(3)) + "  " + r[3])
    for name in report.get("order", []):
        d = deps[name]
        if d.get("groups"):
            lines.append(f"{name} groups: " + ", ".join(f"{g}={lv}" for g, lv in d["groups"].items()))
        if d.get("pick"):
            lines.append(f"{name} pick: " + ", ".join(f"{k}={v}" for k, v in d["pick"].items()))
        if d.get("models"):
            lines.append(f"{name} models: " + ", ".join(f"{g}={lv}" for g, lv in d["models"].items()))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="agent-bridge usage budget")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--own", default=None, help="JSON text of the orchestrator's own usage list")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache")
    args = ap.parse_args(argv)
    import server  # lazy: only the CLI needs the server's resolvers

    config = server._load_config()
    data_dir = Path(server._data_dir())
    now = time.time()
    state = refresh(server._budget_readers(), data_dir / "budget_state.json", data_dir / "quota_history.jsonl",
                    now, force=args.refresh)
    if not server._claude_profile_dir():  # never report the orchestrator's own account
        state.pop("claude", None)
    own = parse_own_usage(args.own) if args.own else None
    report = build_report(state, own, now, config)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(json.dumps(report, indent=1) if args.json else format_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
