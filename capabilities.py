"""Department/lane capability manifest (departments.json) and probe results."""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

CAPS = frozenset({"read", "edit", "shell", "tests", "web", "session_tools", "private_data"})
SIZES = ("S", "M", "L")
ORCHESTRATORS = ("claude-code", "antigravity", "codex")
FAMILIES = ("openai", "anthropic", "google")
_FORBIDDEN_SELF_MODELS = ("opus", "fable")
# Policy caps say what a lane may be given, not what it can do: no probe can prove them.
POLICY_CAPS = frozenset({"session_tools", "private_data"})


@dataclass(frozen=True)
class Lane:
    department: str
    mode: str
    family: str
    caps: frozenset
    unverified: frozenset
    quota_key: str
    max_parallel: int
    start_spacing_seconds: float
    speed_class: int
    models: Mapping[str, str] = field(hash=False)
    efforts: Mapping[str, str] = field(hash=False)
    team: bool
    index: int

    @property
    def is_self(self) -> bool:
        return self.department == "self"

    @property
    def cost_key(self) -> str:
        return f"self:{self.mode}" if self.is_self else self.department

    @property
    def label(self) -> str:
        return "self" if self.is_self else f"{self.department}/{self.mode}"


def load_manifest(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _check_sizes(errs: list, where: str, mapping, self_lane: bool = False) -> None:
    if not isinstance(mapping, dict):
        errs.append(f"{where}: must be an object")
        return
    for k, v in mapping.items():
        if k not in SIZES:
            errs.append(f"{where}: bad size {k!r}")
        if not isinstance(v, str):
            errs.append(f"{where}.{k}: must be a string")
        elif self_lane and any(x in v.lower() for x in _FORBIDDEN_SELF_MODELS):
            errs.append(f"{where}.{k}: self lane must not use {v}")


def _check_caps(errs: list, where: str, caps) -> None:
    if not isinstance(caps, list):
        errs.append(f"{where}: caps must be a list")
        return
    for c in caps:
        if c not in CAPS:
            errs.append(f"{where}: unknown cap {c!r}")


def validate_manifest(doc: dict) -> list[str]:
    errs: list[str] = []
    if not isinstance(doc, dict):
        return ["manifest must be an object"]
    depts = doc.get("departments")
    selfs = doc.get("self")
    if not isinstance(depts, dict) or not depts:
        errs.append("departments: missing or empty")
        depts = {}
    if not isinstance(selfs, dict):
        errs.append("self: missing")
        selfs = {}
    if not isinstance(doc.get("costs"), dict):
        errs.append("costs: must be an object")

    def common(where, e):
        if e.get("family") not in FAMILIES:
            errs.append(f"{where}: bad family {e.get('family')!r}")
        if not isinstance(e.get("quota_key"), str) or not e.get("quota_key"):
            errs.append(f"{where}: quota_key missing")
        if not isinstance(e.get("max_parallel"), int) or e["max_parallel"] < 1:
            errs.append(f"{where}: max_parallel must be int >= 1")
        if not isinstance(e.get("speed_class"), int) or e["speed_class"] < 1:
            errs.append(f"{where}: speed_class must be int >= 1")

    for name, d in depts.items():
        where = f"departments.{name}"
        if not isinstance(d, dict):
            errs.append(f"{where}: must be an object")
            continue
        common(where, d)
        if not isinstance(d.get("start_spacing_seconds"), (int, float)):
            errs.append(f"{where}: start_spacing_seconds must be a number")
        if not isinstance(d.get("team"), bool):
            errs.append(f"{where}: team must be a bool")
        _check_sizes(errs, f"{where}.models", d.get("models"))
        _check_sizes(errs, f"{where}.efforts", d.get("efforts", {}))
        modes = d.get("modes")
        if not isinstance(modes, dict) or not modes:
            errs.append(f"{where}: modes missing or empty")
            continue
        for mode, m in modes.items():
            mw = f"{where}.modes.{mode}"
            if not isinstance(m, dict):
                errs.append(f"{mw}: must be an object")
                continue
            _check_caps(errs, mw, m.get("caps"))
            ver = m.get("verified", {})
            if not isinstance(ver, dict):
                errs.append(f"{mw}: verified must be an object")
                ver = {}
            for c in ver:
                if c not in CAPS:
                    errs.append(f"{mw}: unknown verified cap {c!r}")
                elif c not in (m.get("caps") or []):
                    errs.append(f"{mw}: verified cap {c!r} not in caps")
            if "private_data" in (m.get("caps") or []) and name != "claude":
                errs.append(f"{mw}: private_data only allowed on claude")

    for orch in ORCHESTRATORS:
        if orch not in selfs:
            errs.append(f"self.{orch}: missing")
    for orch, s in selfs.items():
        where = f"self.{orch}"
        if orch not in ORCHESTRATORS:
            errs.append(f"{where}: unknown orchestrator")
        if not isinstance(s, dict):
            errs.append(f"{where}: must be an object")
            continue
        common(where, s)
        _check_caps(errs, where, s.get("caps"))
        _check_sizes(errs, f"{where}.models", s.get("models"), self_lane=True)
        if "private_data" in (s.get("caps") or []) and orch != "claude-code":
            errs.append(f"{where}: private_data only allowed on claude-code")
    return errs


def load_verified(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_verified(path: Path, department: str, mode: str, cap: str, ok: bool, at: str) -> dict:
    path = Path(path)
    data = load_verified(path)
    data[f"{department}/{mode}/{cap}"] = {"ok": bool(ok), "at": at}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data


def _sizes(mapping) -> dict:
    mapping = mapping or {}
    return {s: mapping.get(s, "") for s in SIZES}


def lanes_for(doc: dict, orchestrator: str, verified: dict | None = None) -> list[Lane]:
    verified = verified or {}
    lanes: list[Lane] = []
    for name, d in doc["departments"].items():
        for mode, m in d["modes"].items():
            caps = frozenset(m["caps"])
            proven = set(m.get("verified", {}))
            proven |= {c for c in caps if verified.get(f"{name}/{mode}/{c}", {}).get("ok")}
            lanes.append(Lane(
                department=name, mode=mode, family=d["family"], caps=caps,
                unverified=frozenset(caps - proven - POLICY_CAPS), quota_key=d["quota_key"],
                max_parallel=d["max_parallel"],
                start_spacing_seconds=float(d.get("start_spacing_seconds", 0)),
                speed_class=d["speed_class"], models=_sizes(d.get("models")),
                efforts=_sizes(d.get("efforts")), team=bool(d.get("team")),
                index=len(lanes)))
    s = doc["self"][orchestrator]
    lanes.append(Lane(
        department="self", mode=orchestrator, family=s["family"],
        caps=frozenset(s["caps"]), unverified=frozenset(), quota_key=s["quota_key"],
        max_parallel=s["max_parallel"], start_spacing_seconds=0.0,
        speed_class=s["speed_class"], models=_sizes(s.get("models")),
        efforts=_sizes(None), team=False, index=len(lanes)))
    return lanes
