"""Cost estimates (fractions of the 5h and weekly quota windows) with EMA learning."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

DEFAULT = (0.05, 0.007)
ALPHA = 0.3


def _pair(v) -> tuple[float, float] | None:
    try:
        return float(v[0]), float(v[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None


class CostModel:
    def __init__(self, table: dict, learned: dict | None = None) -> None:
        self._table = table or {}
        self._learned = {k: dict(v) for k, v in (learned or {}).items()}

    def estimate(self, cost_key: str, model: str, size: str) -> tuple[float, float]:
        e = self._learned.get(f"{cost_key}|{model}|{size}") or {}
        base = self._base(cost_key, model, size)
        return (float(e["5h"]) if e.get("5h") is not None else base[0],
                float(e["week"]) if e.get("week") is not None else base[1])

    def _base(self, cost_key: str, model: str, size: str) -> tuple[float, float]:
        sec = self._table.get(cost_key) or {}
        for m, s in ((model, size), ("", size), ("", "M")):
            p = _pair((sec.get(m) or {}).get(s))
            if p:
                return p
        return DEFAULT

    def observe(self, cost_key, model, size, delta_5h, delta_week, share: float = 1.0) -> None:
        if delta_5h is None and delta_week is None:
            return
        key = f"{cost_key}|{model}|{size}"
        e = self._learned.setdefault(key, {"n": 0})
        for field, delta in (("5h", delta_5h), ("week", delta_week)):
            if delta is None:
                continue
            v = float(delta) * share
            old = e.get(field)
            e[field] = v if old is None else ALPHA * v + (1 - ALPHA) * old
        e["n"] = e.get("n", 0) + 1

    def learned(self) -> dict:
        return {k: dict(v) for k, v in self._learned.items()}

    @classmethod
    def load(cls, table: dict, state_path: Path) -> "CostModel":
        try:
            data = json.loads(Path(state_path).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        return cls(table, data)

    def save(self, state_path: Path) -> None:
        path = Path(state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._learned, f, indent=2)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def quota_delta(before: dict | None, after: dict | None) -> tuple[float | None, float | None]:
    def one(k):
        try:
            d = float(before[k]) - float(after[k])
        except (TypeError, KeyError, ValueError):
            return None
        return d if d >= 0 else None
    return one("left_5h"), one("left_week")


def _quota_key(record: dict):
    # Job records carry `agent`; dispatch records may also carry `quota_key`.
    return record.get("quota_key") or record.get("agent")


def overlap_share(job: dict, others: list[dict]) -> float:
    inf = float("inf")
    s = job.get("started_at") or 0
    e = job.get("finished_at") or inf
    n = 0
    for o in others:
        if o.get("job_id") == job.get("job_id") or _quota_key(o) != _quota_key(job):
            continue
        os_ = o.get("started_at") or 0
        oe = o.get("finished_at") or inf
        if os_ < e and s < oe:
            n += 1
    return 1 / (1 + n)
