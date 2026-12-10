"""Task briefs: validation and rendering (spec 6.1, 6.6)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from capabilities import CAPS, SIZES

REQUIRED = ("id", "goal", "inputs", "needs", "size", "output", "done")
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
REVIEW_FINDINGS = (
    "## Review findings\n"
    "The inputs include a review's summary and the reviewers' full reports with their repros. "
    "Read the reports first. The task's Notes may hold scope decisions (skip a finding, leave it to "
    "another branch); every other finding in files you own is yours. "
    "For each finding: reproduce it first; fix it only if it reproduces and breaks the spec; "
    "add a test that fails before your fix. End your answer with a list of the findings you skipped and why.")


@dataclass
class Brief:
    id: str
    goal: str
    inputs: list[str]
    needs: frozenset
    size: str
    output: str
    done: str
    owned_paths: list[str] = field(default_factory=list)
    cwd: str = ""
    contract: str = ""
    pin: str = ""
    jury: int = 0
    notes: str = ""
    from_review: str = ""

    @property
    def writes(self) -> bool:
        return "edit" in self.needs


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _str_list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    return [str(x) for x in v]


_SENTENCE_END = re.compile(r"(?<![0-9])[.!?]+(?=\s|$)")


def split_sentences(text: str) -> list[str]:
    """Sentences of text; a period right after a digit ("1. slugify") does not end one."""
    parts, start = [], 0
    for m in _SENTENCE_END.finditer(text):
        parts.append(text[start:m.end()].strip())
        start = m.end()
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def first_sentence_subject(text: str, limit: int = 72) -> str:
    """First sentence on one line; over limit it is cut at a word boundary and gets an ellipsis."""
    sentences = split_sentences(text or "")
    sentence = " ".join(sentences[0].split()) if sentences else ""
    if len(sentence) <= limit:
        return sentence
    cut = sentence[:limit]
    if sentence[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "…"


def parse_task(raw: dict) -> tuple[Brief | None, list[str], list[str]]:
    problems: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return None, ["task: must be an object"], warnings
    for name in REQUIRED:
        if _blank(raw.get(name)):
            problems.append(f"{name}: missing")
    for name in ("goal", "output", "done"):
        value = raw.get(name)
        if not _blank(value) and not isinstance(value, str):
            problems.append(f"{name}: must be a string")
    tid = raw.get("id")
    if not _blank(tid) and not (isinstance(tid, str) and _ID_RE.fullmatch(tid)):
        problems.append("id: must match [A-Za-z0-9_-]{1,40}")
    needs_raw = raw.get("needs")
    needs: frozenset = frozenset()
    if not _blank(needs_raw):
        if isinstance(needs_raw, str):
            needs_raw = [needs_raw]
        try:
            needs = frozenset(needs_raw)
            bad = sorted(str(n) for n in needs if n not in CAPS)
        except TypeError:
            needs, bad = frozenset(), ["?"]
        if bad:
            problems.append(f"needs: unknown capability {', '.join(bad)} "
                            f"(valid: {', '.join(sorted(CAPS))})")
    size = raw.get("size")
    if not _blank(size) and size not in SIZES:
        problems.append(f"size: must be one of {', '.join(SIZES)}")
    review = raw.get("from_review")
    if not _blank(review) and not isinstance(review, str):
        problems.append("from_review: must be a job id string")
    owned = _str_list(raw.get("owned_paths"))
    cwd = raw.get("cwd") or ""
    done = raw.get("done")
    jury = raw.get("jury", 0)
    if "edit" in needs:
        if not owned:
            problems.append("owned_paths: required for a task that edits")
        if _blank(cwd):
            problems.append("cwd: required for a task that edits")
        if isinstance(done, str) and not _blank(done) and ("\n" in done.strip()):
            problems.append("done: must be a single-line command for a task that edits")
    if jury is None:
        jury = 0
    if isinstance(jury, bool) or jury not in (0, 2, 3):
        problems.append("jury: must be 0, 2 or 3")
    goal = raw.get("goal")
    if isinstance(goal, str):
        sentences = split_sentences(goal)
        if len(goal) > 600 or len(sentences) > 3:
            warnings.append("goal: longer than 3 sentences or 600 chars; split or move detail to the contract")
    if problems:
        return None, problems, warnings
    brief = Brief(
        id=tid, goal=goal, inputs=_str_list(raw.get("inputs")), needs=needs,
        size=size, output=raw["output"], done=done.strip(), owned_paths=owned,
        cwd=str(cwd), contract=raw.get("contract") or "", pin=raw.get("pin") or "",
        jury=jury, notes=raw.get("notes") or "",
        from_review=review.strip() if isinstance(review, str) else "",
    )
    return brief, problems, warnings


READ_ONLY_RULE = (
    "## Read-only\n"
    "Change, create or delete nothing in the working folder or the repository. "
    "The repository's .git folder counts too: no commits, stash, worktree add or "
    "`merge-tree --write-tree`. To run code, use a temporary copy such as `git archive`. "
    "Put scratch files (sample data, databases, scripts) in the system temp folder "
    "and delete them when you finish.")


def render(brief: Brief, *, worktree: str = "", report_path: str = "", member_note: str = "") -> str:
    parts = [f"## Goal\n{brief.goal}"]
    if brief.inputs:
        parts.append("## Inputs\n" + "\n".join(f"- {i}" for i in brief.inputs))
    if brief.from_review:
        parts.append(REVIEW_FINDINGS)
    if brief.contract:
        parts.append(f"## Contract\nRead {brief.contract} first and keep to its interfaces.")
    if brief.notes:
        parts.append(f"## Notes\n{brief.notes}")
    if not brief.writes:
        rule = READ_ONLY_RULE
        if report_path:
            rule = rule.replace("Change, create or delete nothing in the working folder or the repository.",
                                "Apart from creating the report specified under Output, change, create or "
                                "delete nothing in the working folder or the repository.")
        parts.append(rule)
    if member_note:
        parts.append(f"## Your lane\n{member_note}")
    if brief.owned_paths:
        text = "## You own\n" + "\n".join(f"- {p}" for p in brief.owned_paths)
        text += "\nChange nothing outside these paths"
        text += ", except to create the report specified under Output." if report_path else "."
        if worktree:
            text += f" You are working in {worktree}."
        if brief.writes:
            text += (" Do not stage or commit (no `git add`, no `git commit`); "
                     "the bridge commits your work when you finish. "
                     "Keep each file's existing line endings.")
            text += " Keep scratch files inside your worktree or the system temp folder"
            text += "." if report_path else "; create nothing elsewhere."
        parts.append(text)
    if brief.done:
        if brief.writes:
            parts.append(
                f"## Done when\n`{brief.done}` passes. The bridge runs it after you finish; "
                "run it yourself first if you can.")
        else:
            parts.append(f"## Done when\nAcceptance: {brief.done}")
    if brief.output:
        output = brief.output
        if report_path:
            output += (f"\nWhen you finish, also write your final report, exactly as you return it, "
                       f"as UTF-8 to `{report_path}`")
            if brief.writes:
                output += (". It is the only file you may create outside your worktree/owned paths "
                           "and the system temp folder.")
            else:
                output += "; it is the only file you may create outside the system temp folder."
        parts.append(f"## Output\n{output}")
    return "\n\n".join(parts)
