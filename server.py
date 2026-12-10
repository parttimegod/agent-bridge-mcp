"""agent-bridge-mcp: unified parallel cross-agent orchestrator MCP server.

Allows one orchestrator (Claude Code, Codex, or Antigravity) to delegate tasks
in parallel to the other AI coding agents.
"""
from __future__ import annotations

import asyncio
import json
import ctypes
from contextlib import contextmanager, ExitStack
import hashlib
import re
import statistics
import subprocess
from datetime import datetime, timedelta, timezone
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import budget
import capabilities
import dispatch
import jobstore
import jury
import secrets_guard
import worktrees
from costs import CostModel
from peek import peek
from plans import _file_lock

try:  # pragma: no cover - exercised in real MCP runtime
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
    except ImportError:
        from mcp.server.fastmcp import FastMCP
except Exception:  # pragma: no cover - allows unit tests without mcp installed
    class FastMCP:  # type: ignore[no-redef]
        def __init__(self, name: str) -> None:
            self.name = name

        def tool(self, *args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

        def run(self) -> None:
            raise SystemExit("Missing dependency: install with `uv pip install mcp`.")

PROJECT_DIR = Path(__file__).resolve().parent
AI_CODING_ROOT = Path(os.environ.get("AI_CODING_ROOT") or Path(__file__).resolve().parent)
CONFIG_PATH = Path(os.environ.get("AGENT_BRIDGE_CONFIG_PATH", PROJECT_DIR / "config.json"))

BRIDGE_VERSION = "0.5.0"
MAX_DEPTH = int(os.environ.get("AGENT_BRIDGE_MAX_DEPTH", "1"))
CURRENT_DEPTH = int(os.environ.get("AGENT_BRIDGE_DEPTH", "0"))
ALLOWED_CODEX_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
# Departments that may never see private material; the caller must use claude or do the work itself.
PRIVATE_BLOCKED_AGENTS = frozenset({"codex", "antigravity"})
# Deny rules for every Claude department run (--disallowedTools). Read() and Edit() rules cover
# Claude's own file tools only: Bash cannot be path-filtered, so a `cat` of these files still works.
# This closes the easy route, it is not a sandbox. No Grep()/Write() rules: Claude Code documents that
# Edit() rules cover all built-in edit tools (Write included), that Read() deny rules are applied to
# Grep/Glob too (best effort), and that Grep(path)/Write(path) rules never match anything.
CLAUDE_DENY_RULES = tuple(f"{tool}({path})" for path in (
    "~/.claude*/.credentials.json", "~/.codex/auth.json", "~/.gemini/oauth_creds.json", "~/.ssh/**")
    for tool in ("Read", "Edit"))
ALLOWED_CLAUDE_MODES = {"read", "edit", "auto", "manual", "dontAsk", "bypassPermissions"}
ALLOWED_AGY_MODES = {"plan", "accept-edits", "auto"}

DEFAULT_ALLOWED_MODES = {
    "codex": ["read-only", "workspace-write"],
    "claude": ["read", "edit", "auto", "manual", "dontAsk"],
    "antigravity": ["plan", "accept-edits"],
}
_LOOP_PRIMITIVES: dict[int, dict[str, Any]] = {}
_CONFIG_ERROR = ""
_WINDOWS_JOB = None


def _loop_primitive(name, factory):
    loop = asyncio.get_running_loop()
    entry = _LOOP_PRIMITIVES.setdefault(id(loop), {"loop": loop})
    if name not in entry:
        entry[name] = factory()
    return entry[name]


_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TASKS: dict[str, asyncio.Task[dict[str, Any]]] = {}

DELEGATION_GUARD_HEADER = (
    "[Subagent Boundary] You were invoked as a delegated worker via agent-bridge. "
    "Complete the task directly and do NOT re-delegate via agent-bridge."
    " Do not spawn subagents or background agents."
    " Run every shell command in the foreground; never start background commands, "
    "because the job ends with your last message."
)

server = FastMCP("agent-bridge-mcp")

TEAM_DEFAULTS = {
    "codex": ("gpt-6.2-astra", "gpt-6.2-sol"),
    "antigravity": ("gemini-4-argon-high", "gemini-4-hydrogen-high"),
}


def _team_models(agent, config, available=None):
    """available: Antigravity model ids the CLI accepts; a configured model it does not offer is replaced."""
    head, worker = TEAM_DEFAULTS[agent]
    models = {"head": config.get(f"{agent}_team_model", head),
              "worker": config.get(f"{agent}_team_worker_model", worker)}
    if agent == "antigravity" and available:
        fallback = budget.pick_antigravity({}, config, available)
        if models["head"] not in available:
            models["head"] = fallback["team_head"]
        if models["worker"] not in available:
            models["worker"] = fallback["team_worker"]
    return models


# agy ends a headless turn, with no answer, on the first tool call that needs approval; these lines
# keep the model away from such calls and ask for the answer as the last message.
AGY_WEB_RULE = ("Web: search_web finds pages; to open a page or PDF and read its actual text, call the MCP "
                "tool web-fetch/fetch_url (arguments: url, optional start and max_chars to page through long "
                "documents). Cite the canonical URL you opened, not search redirect links. ")
AGY_RUN_RULES = {
    "plan": ("This run is read-only and cannot ask for approval: read any file by absolute path, but do not "
             "edit files, run shell commands or call any other MCP tool; such calls are refused. "
             + AGY_WEB_RULE + "End your turn with the complete answer as your final message."),
    "accept-edits": ("This run cannot ask for approval: read any file and edit files inside the working "
                     "folder, but do not run shell commands, call any other MCP tool or edit anything outside "
                     "the working folder; such calls are refused. " + AGY_WEB_RULE
                     + "End your turn with a short summary of what you changed."),
}


def _worker_prompt(agent, prompt, team, worker="", mode=""):
    header = DELEGATION_GUARD_HEADER
    if team:
        worker = worker or _team_models(agent, _load_config())["worker"]
        header = ("[Team lead] An orchestrator gave you this job. Where its parts are independent, "
                  "do it with your own built-in sub-agents: split it, give each part to a sub-agent "
                  f"(use {worker} for them unless the task names another), check their work, and "
                  "answer in the requested format. Never call agent-bridge tools, "
                  "and never start another top-level agent.")
    rules = AGY_RUN_RULES.get(mode) if agent == "antigravity" else None
    if rules:
        header = f"{header}\n{rules}"
    return f"{header}\n\n{prompt}"


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _load_config() -> dict[str, Any]:
    global _CONFIG_ERROR
    _CONFIG_ERROR = ""
    try:
        if not CONFIG_PATH.is_file():
            return {}
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config must be a JSON object")
        return data
    except (OSError, ValueError) as exc:
        _CONFIG_ERROR = f"{type(exc).__name__}: {exc}"
        return {}


# A delegated Claude worker can run on a different account: its own Claude Code profile
# directory (CLAUDE_CONFIG_DIR). The parent's CLAUDE*/ANTHROPIC* env is dropped for it,
# because the desktop app hands its own account to child processes that way
# (ANTHROPIC_BASE_URL, CLAUDE_CODE_*), which would override the profile's login.
CLAUDE_PROFILE_ENV_PREFIXES = ("CLAUDE", "ANTHROPIC")
CLAUDE_PROFILE_ENV_KEEP = ("CLAUDE_CODE_GIT_BASH_PATH",)


def _claude_profile_dir() -> str:
    """Profile dir for delegated Claude workers; '' means the orchestrator's own account."""
    raw = os.environ.get("AGENT_BRIDGE_CLAUDE_CONFIG_DIR", "").strip()
    if not raw:
        raw = str(_load_config().get("claude_config_dir") or "").strip()
    if not raw:
        return ""
    return str(Path(os.path.expandvars(os.path.expanduser(raw))))


def _claude_worker_env() -> tuple[dict[str, str], tuple[str, ...]]:
    profile = _claude_profile_dir()
    extra = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    if profile:
        extra["CLAUDE_CONFIG_DIR"] = profile
    for key in CLAUDE_PROFILE_ENV_KEEP:
        if os.environ.get(key):
            extra[key] = os.environ[key]
    return extra, tuple(dict.fromkeys((*CLAUDE_PROFILE_ENV_PREFIXES, *_strip_prefixes())))


def _same_claude_account():
    account = os.environ.get("CLAUDE_CODE_ACCOUNT_UUID")
    profile = _claude_profile_dir()
    if not account or not profile:
        return False
    try:
        data = json.loads((Path(profile) / ".claude.json").read_text(encoding="utf-8"))
        return data.get("oauthAccount", {}).get("accountUuid") == account
    except (OSError, ValueError, AttributeError):
        return False


def _strip_prefixes():
    return tuple(_load_config().get("strip_env_prefixes",
                 ["CLAUDE", "ANTHROPIC", "USE_LOCAL_OAUTH", "USE_STAGING_OAUTH"]))


def _check_depth() -> dict[str, Any] | None:
    if CURRENT_DEPTH >= MAX_DEPTH:
        return {
            "ok": False,
            "error": "RECURSION_LIMIT_REACHED",
            "message": f"Current agent-bridge depth ({CURRENT_DEPTH}) reached MAX_DEPTH ({MAX_DEPTH}). Solve directly without delegating further.",
        }
    return None


def _validate_arguments(**values):
    for field, value in values.items():
        if value not in (None, "") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}", str(value)):
            return {"ok": False, "error": "INVALID_ARGUMENT", "detail": f"Invalid field: {field}"}
    return None


def _validate_cwd(cwd: str) -> tuple[str | None, dict[str, Any] | None]:
    target = (cwd or "").strip()
    if not target:
        try:
            target = str(Path.cwd())
        except OSError:
            target = str(AI_CODING_ROOT if AI_CODING_ROOT.is_dir() else PROJECT_DIR)
    p = Path(target)
    if not p.is_dir():
        return None, {"ok": False, "error": "INVALID_CWD", "detail": f"Directory does not exist: {target}"}
    return str(p.resolve()), None


def _resolve_claude() -> str | None:
    override = os.environ.get("CLAUDE_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("claude")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(default) if default.is_file() else None


def _resolve_codex_cmd() -> list[str] | None:
    override = os.environ.get("CODEX_BIN", "").strip()
    if override and Path(override).is_file():
        return [override]
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", ""))
        codex_js = appdata / "npm" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node_exe = shutil.which("node") or str(appdata / "npm" / "node.exe")
        if codex_js.is_file() and node_exe and Path(node_exe).is_file():
            return [node_exe, str(codex_js)]
        found_exe = shutil.which("codex.exe")
        if found_exe:
            return [found_exe]
        found_cmd = shutil.which("codex.cmd") or shutil.which("codex")
        if found_cmd:
            return ["cmd.exe", "/c", found_cmd]
        return None
    found = shutil.which("codex")
    return [found] if found else None


def _resolve_agy() -> str | None:
    override = os.environ.get("AGY_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("agy")
    if found:
        return found
    if os.name == "nt":
        default = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
        return str(default) if default.is_file() else None
    return None


def subprocess_create_no_window() -> int:
    return 0x08000000 if os.name == "nt" else 0


def _child_env(env_extra=None, remove_prefixes=()) -> dict[str, str]:
    prefixes = tuple(str(p).upper() for p in remove_prefixes)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(prefixes)}
    env["AGENT_BRIDGE_DEPTH"] = str(CURRENT_DEPTH + 1)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_extra or {})
    return env


def _kill_tree_sync(proc, job=None) -> None:
    if job:
        kernel, handle = job
        try:
            kernel.TerminateJobObject(handle, 1)
        except Exception:
            pass
    try:
        if os.name == "nt" and proc.returncode is None:
            killed = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=subprocess_create_no_window(),
            )
            if killed.returncode == 0 and proc.returncode is not None:
                return
        if proc.returncode is None:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


async def _terminate_proc_tree(proc, job=None) -> None:
    _kill_tree_sync(proc, job)
    try:
        await asyncio.wait_for(proc.wait(), timeout=3)
    except Exception:
        pass


def _assign_windows_job(proc):
    """Keep the bridge kill-on-close job and return a per-run, non-killing job."""
    global _WINDOWS_JOB
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes
        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]
        class BASIC_LIMITS(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]
        class EXTENDED_LIMITS(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMITS), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                    ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        if _WINDOWS_JOB is None:
            handle = kernel.CreateJobObjectW(None, None)
            if not handle:
                return
            limits = EXTENDED_LIMITS()
            limits.BasicLimitInformation.LimitFlags = 0x2000
            if not kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                kernel.CloseHandle(handle)
                return
            _WINDOWS_JOB = handle
        handle = kernel.OpenProcess(0x0100 | 0x0001, False, proc.pid)
        if handle:
            try:
                kernel.AssignProcessToJobObject(_WINDOWS_JOB, handle)
                run_job = kernel.CreateJobObjectW(None, None)
                if run_job:
                    if kernel.AssignProcessToJobObject(run_job, handle):
                        return kernel, run_job
                    kernel.CloseHandle(run_job)
            finally:
                kernel.CloseHandle(handle)
    except Exception:
        pass


def _job_process_count(job):
    if not job:
        return 0
    kernel, handle = job
    # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (class 1), ActiveProcesses offset 40.
    class Accounting(ctypes.Structure):
        _fields_ = [(name, ctypes.c_longlong) for name in
                    ("user", "kernel", "period_user", "period_kernel")] + [
                        (name, ctypes.c_uint32) for name in
                        ("faults", "total", "active", "terminated")]
    accounting = Accounting()
    if not kernel.QueryInformationJobObject(handle, 1, ctypes.byref(accounting),
                                             ctypes.sizeof(accounting), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return accounting.active


async def _run_subprocess(cmd, cwd, stdin_text, timeout_seconds,
                          env_extra=None, env_remove_prefixes=(),
                          output_paths: tuple[Path, Path] | None = None) -> dict[str, Any]:
    started = time.monotonic()
    with ExitStack() as stack:
        try:
            stdout, stderr = (
                stack.enter_context(path.open("a+b") if path else tempfile.TemporaryFile())
                for path in output_paths or (None, None)
            )
            stdout_start = stdout.seek(0, os.SEEK_END)
            stderr_start = stderr.seek(0, os.SEEK_END)
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=stdout, stderr=stderr,
                env=_child_env(env_extra, env_remove_prefixes),
                creationflags=subprocess_create_no_window())
        except OSError as exc:
            return {"ok": False, "error": "SPAWN_FAILED", "detail": str(exc),
                    "duration_seconds": round(time.monotonic() - started, 3)}
        try:
            job = _assign_windows_job(proc)
        except Exception:
            job = None
        error, warnings = None, []
        async def feed_and_wait():
            try:
                proc.stdin.write(stdin_text.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()
            await proc.wait()
        try:
            try:
                await asyncio.wait_for(feed_and_wait(), timeout=max(0.01, float(timeout_seconds)))
            except asyncio.TimeoutError:
                error = "TIMEOUT"
                await _terminate_proc_tree(proc, job)
            if error is None and job:
                deadline = time.monotonic() + 2
                while True:
                    try:
                        count = _job_process_count(job)
                    except Exception:
                        count = None  # Job accounting is best effort.
                    if not count or time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(0.05)
                if count:
                    warnings.append(f"LEFTOVER_PROCESSES: {count} still running after the worker exited")
            # Resume turns share a log, while each parser consumes only its own turn.
            stdout.seek(stdout_start)
            stderr.seek(stderr_start)
            result = {
                "ok": error is None and proc.returncode == 0, "returncode": proc.returncode,
                "stdout": stdout.read().decode("utf-8", errors="replace"),
                "stderr": stderr.read().decode("utf-8", errors="replace"),
                "duration_seconds": round(time.monotonic() - started, 3),
                "_started": True, "warnings": warnings,
            }
            if error:
                result.update(error=error, detail=f"Process exceeded {timeout_seconds}s timeout.")
            return result
        except asyncio.CancelledError:
            await _terminate_proc_tree(proc, job)
            raise
        finally:
            if job:
                try:
                    job[0].CloseHandle(job[1])
                except Exception:
                    pass


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    found = None
    position = 0
    text = text or ""
    while position < len(text):
        position = text.find("{", position)
        if position < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, position)
            if isinstance(obj, dict):
                found = obj
            position = end
        except ValueError:
            position += 1
    return found


QUOTA_PATTERN = re.compile(
    r"hit your usage limit|usage limit|hit your .*limit|limit reached|quota (?:reached|exceeded)|"
    r"individual quota|rate.?limit|RESOURCE_EXHAUSTED|out of (?:usage|credits)", re.I)
AUTH_PATTERN = re.compile(
    r"not logged in|please run /login|codex login|login required|invalid api key|"
    r"authentication_error|unauthenticated|unauthorized", re.I)


def _classify_failure(text):
    if QUOTA_PATTERN.search(text):
        return "QUOTA_EXHAUSTED"
    if AUTH_PATTERN.search(text):
        return "AUTH_REQUIRED"
    return "WORKER_ERROR"


def _reset_time(text, now=None):
    now = time.time() if now is None else now
    match = re.search(r"Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text, re.I)
    if match and any(match.groups()):
        h, m, sec = (int(v or 0) for v in match.groups())
        return now + h * 3600 + m * 60 + sec
    match = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b(?:\s*\(([A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)+|UTC)\))?",
                      text, re.I)
    if match:
        hour, minute, meridiem, zone = match.groups()
        hour, minute = int(hour), int(minute or 0)
        if 1 <= hour <= 12 and minute < 60:
            hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
            tz = None
            if zone:
                try:
                    tz = ZoneInfo(zone)
                except Exception:
                    tz = None
            current = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now)
            reset = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset.timestamp() <= now:
                reset += timedelta(days=1)
            return reset.timestamp()
    match = re.search(
        r"try again at\s+([A-Za-z]{3})\s+(\d+)(?:st|nd|rd|th)?,\s*(\d{4})\s+(\d+:\d{2}\s*[AP]M)",
        text, re.I)
    try:
        if match:
            month, day, year, clock = match.groups()
            return datetime.strptime(f"{month} {day} {year} {clock}", "%b %d %Y %I:%M %p").timestamp()
        match = re.search(r"try again at\s+(\d+:\d{2}\s*[AP]M)", text, re.I)
        if match:
            clock = datetime.strptime(match[1], "%I:%M %p")
            current = datetime.fromtimestamp(now)
            reset = current.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
            if reset.timestamp() <= now:
                reset += timedelta(days=1)
            return reset.timestamp()
    except ValueError:
        pass
    return None


def _process_result(res, agent):
    return {"ok": bool(res.get("ok")) and res.get("returncode", 0) == 0, "agent": agent, "output": "",
            "error": res.get("error") if not res.get("ok") else None,
            "duration_seconds": res.get("duration_seconds", 0),
            "_started": res.get("_started", "returncode" in res or res.get("error") == "TIMEOUT"),
            "warnings": list(res.get("warnings") or [])}


def _failure(result, text, res, error=None, *, error_text=None):
    full = str(text if error_text is None else error_text or "") + "\n" + str(res.get("stderr", ""))
    result.update(ok=False, error=error or _classify_failure(full),
                  detail=str(text or res.get("detail") or res.get("stderr") or f"exit={res.get('returncode')}").strip(),
                  _cooldown_text=full)
    return result


def _usage(values, mapping):
    return {target: values[source] for source, target in mapping.items()
            if isinstance(values.get(source), (int, float))}


def _parse_claude_output(res: dict[str, Any]) -> dict[str, Any]:
    stdout = res.get("stdout", "")
    events = _json_events(stdout)
    parsed = next((e for e in reversed(events) if e.get("type") == "result"), None)
    streamed = any(e.get("type") in ("system", "assistant", "user") for e in events)
    if parsed is None and not streamed:
        parsed = _extract_last_json_object(stdout)
    result = _process_result(res, "claude")
    result["meta"] = {"profile": _claude_profile_dir() or "orchestrator"}
    if parsed is None and streamed:
        # The stream stopped before its result event (a timeout or a crash): keep the text it streamed.
        texts = [block.get("text", "") for e in events if e.get("type") == "assistant"
                 for block in ((e.get("message") or {}).get("content") or [])
                 if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
        result["output"] = "\n\n".join(t.strip() for t in texts if t.strip())
        init = next((e for e in events if e.get("type") == "system" and e.get("session_id")), None)
        if init:
            result["session_id"] = init["session_id"]
        if result["output"]:
            result["warnings"].append("PARTIAL_OUTPUT: claude stopped before its final result; this is the text it had streamed")
        _failure(result, res.get("stderr") or res.get("detail") or "claude stopped without a result event",
                 res, res.get("error") or ("WORKER_ERROR" if result["ok"] else None), error_text="")
    elif parsed is None:
        result["output"] = stdout.strip()
        if not result["ok"]:
            _failure(result, res.get("stderr") or result["output"], res, res.get("error"), error_text="")
    else:
        value = parsed.get("result")
        result["output"] = value if isinstance(value, str) else ""
        if parsed.get("session_id"):
            result["session_id"] = parsed["session_id"]
        result["ok"] = result["ok"] and not parsed.get("is_error", False)
        models = parsed.get("modelUsage") or {}
        if isinstance(models, dict):
            result["models_used"] = list(models)
            usage = {}
            mapping = {"inputTokens": "input", "outputTokens": "output",
                       "cacheReadInputTokens": "cache_read", "cacheCreationInputTokens": "cache_write"}
            for model_usage in models.values():
                if isinstance(model_usage, dict):
                    for key, amount in _usage(model_usage, mapping).items():
                        usage[key] = usage.get(key, 0) + amount
            if isinstance(parsed.get("total_cost_usd"), (float, int)):
                usage["cost_usd"] = parsed["total_cost_usd"]
            result["usage"] = usage
        meta = result["meta"]
        if parsed.get("num_turns") is not None:
            meta["num_turns"] = parsed["num_turns"]
        denials = parsed.get("permission_denials") or []
        meta["permission_denials"] = len(denials)
        warnings = []
        if denials:
            descriptions = []
            for denial in denials[:5]:
                command = (denial.get("tool_input") or {}).get("command", "")
                descriptions.append(f"{denial.get('tool_name', '?')}: {str(command)[:80]}")
            warnings.append(f"{len(denials)} tool call(s) denied: " + "; ".join(descriptions))
        spawned = (parsed.get("subagent_stats") or {}).get("spawned", 0)
        if spawned:
            warnings.append(f"worker spawned {spawned} subagent(s)")
        result.setdefault("warnings", []).extend(warnings)
        if not result["ok"]:
            subtype = parsed.get("subtype")
            status = parsed.get("api_error_status")
            error = res.get("error")
            text = str(value or parsed.get("error") or parsed.get("terminal_reason") or subtype or res.get("stderr") or "")
            if not error:
                if subtype == "error_max_budget_usd" or parsed.get("terminal_reason") == "budget_exhausted":
                    error = "BUDGET_EXHAUSTED"
                elif subtype == "error_max_turns":
                    error = "MAX_TURNS"
                elif str(status) == "429":
                    error = "QUOTA_EXHAUSTED"
                elif str(status) in ("401", "403"):
                    error = "AUTH_REQUIRED"
            _failure(result, text, res, error, error_text=str(parsed.get("result") or "") if parsed.get("is_error") else "")
    if result.get("error") == "AUTH_REQUIRED":
        result["detail"] = (result.get("detail", "") + f" Run {PROJECT_DIR / 'login-claude-worker.ps1'} to log in to the worker profile.")
    return result


# agy reports a call that needed approval in a headless run as "user denied" (and ends the turn), and a call
# that a deny rule stopped as "Permission denied ... deny rule" (and goes on).
AGY_DENIAL = re.compile(r'permission check failed for (\w+) "(.*?)": (user denied|Permission denied)', re.S)


def _agy_stream(stdout):
    """Read agy's stream-json events; None when stdout holds no events (an envelope or plain text)."""
    events = [event for event in _json_events(stdout) if isinstance(event.get("event"), str)]
    if not events:
        return None
    info = {"result": None, "conversation_id": "", "refused": [], "blocked": [], "partial": ""}
    texts = {}
    for event in events:
        if event["event"] == "init":
            info["conversation_id"] = str(event.get("conversation_id") or "")
        elif event["event"] == "result" and isinstance(event.get("result"), dict):
            info["result"] = event["result"]
        step = event.get("step_update")
        if not isinstance(step, dict):
            continue
        if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
            texts[step.get("step_index")] = texts.get(step.get("step_index"), "") + step["text_delta"]
        tool = step.get("tool_info")
        error = tool.get("error") if isinstance(tool, dict) else None
        match = AGY_DENIAL.search(str(error.get("message") or "")) if isinstance(error, dict) else None
        if match:
            target = " ".join(match[2].split())
            call = f"{match[1]}({target[:157] + '...' if len(target) > 160 else target})"
            bucket = info["refused"] if match[3] == "user denied" else info["blocked"]
            if call not in bucket:
                bucket.append(call)
    if texts:
        info["partial"] = list(texts.values())[-1]
    return info


def _parse_agy_output(res: dict[str, Any]) -> dict[str, Any]:
    stream = _agy_stream(res.get("stdout", ""))
    parsed = stream["result"] if stream else _extract_last_json_object(res.get("stdout", ""))
    result = _process_result(res, "antigravity")
    if stream is not None and parsed is None:
        # The stream stopped before its result event (a timeout or a crash): keep the answer text it streamed.
        result["output"] = stream["partial"].strip()
        result["session_id"] = stream["conversation_id"] or None
        if result["output"]:
            result["warnings"].append("PARTIAL_OUTPUT: agy stopped before its final result; this is the text it had streamed")
        _failure(result, res.get("stderr") or res.get("detail") or "agy stopped without a result event",
                 res, res.get("error") or ("WORKER_ERROR" if result["ok"] else None))
        # Kept for _run_antigravity, which resumes such a run once; _finalize drops it.
        result["_no_result"] = res.get("error") not in ("TIMEOUT", "CANCELLED")
    elif parsed is not None and ("status" in parsed or "response" in parsed or "error" in parsed):
        result["output"] = str(parsed.get("response") or "").strip()
        result["ok"] = result["ok"] and not parsed.get("error") and str(parsed.get("status", "SUCCESS")).upper() == "SUCCESS"
        result["session_id"] = parsed.get("conversation_id") or (stream or {}).get("conversation_id") or None
        result["meta"] = {k: parsed[k] for k in ("status", "num_turns", "finished_reason") if parsed.get(k) is not None}
        result["usage"] = _usage(parsed.get("usage") or {},
                                  {"input_tokens": "input", "output_tokens": "output", "cache_read_tokens": "cache_read"})
        warnings = []
        denied = parsed.get("denied_actions") or []
        refused = (stream or {}).get("refused") or []
        blocked = (stream or {}).get("blocked") or []
        # Kept for _run_antigravity, which resumes a turn that such a refusal ended; _finalize drops them.
        result["_refused"] = refused
        result["_denied"] = [str(item.get("action") if isinstance(item, dict) else item) for item in denied]
        if refused:
            warnings.append(f"REFUSED: a headless agy run cannot ask for approval and refused {len(refused)} "
                            "call(s): " + ", ".join(refused)[:400])
        elif denied:
            warnings.append(f"{len(denied)} action(s) denied: " + str(denied)[:400])
        if blocked:
            warnings.append(f"BLOCKED: the bridge's permission rules denied {len(blocked)} call(s): "
                            + ", ".join(blocked)[:400])
        reason = parsed.get("finished_reason")
        if reason and reason != "normal":
            warnings.append(f"finished_reason: {reason}")
        result.setdefault("warnings", []).extend(warnings)
        if not result["ok"]:
            _failure(result, parsed.get("error") or res.get("stderr", ""), res, res.get("error"),
                     error_text=str(parsed.get("error") or "") + "\n" + str(parsed.get("status") or ""))
    else:
        result["output"] = res.get("stdout", "").strip()
        if not result["ok"]:
            _failure(result, res.get("stderr"), res, res.get("error"))
    notices = [line for line in res.get("stderr", "").splitlines()
               if line.lower().startswith(("jetski:", "[agy]", "warning:", "agy_error:"))][:3]
    result.setdefault("warnings", []).extend(notices)
    result["_stderr"] = str(res.get("stderr") or "").strip()[-300:]
    return result


def _json_events(text):
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
        except ValueError:
            pass
    return events


def _error_warnings(errors):
    return list(dict.fromkeys(str(message)[:300] for message in errors
                             if message and "is deprecated" not in str(message).lower()))[:5]


_CODEX_MCP_CACHE = None
_AGY_QUOTA_CACHE = (0.0, None)


def _codex_mcp_names():
    global _CODEX_MCP_CACHE
    if _CODEX_MCP_CACHE is not None:
        return _CODEX_MCP_CACHE
    names = []
    try:
        cmd = _resolve_codex_cmd()
        if cmd:
            result = subprocess.run([*cmd, "--disable", "plugins", "mcp", "list", "--json"],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=15,
                                    creationflags=subprocess_create_no_window(),
                                    env=_child_env(None, _strip_prefixes()))
            values = json.loads(result.stdout)
            if result.returncode == 0 and isinstance(values, list):
                names = [item["name"] for item in values if isinstance(item, dict) and item.get("name")]
    except Exception:
        pass
    if not names:
        try:
            path = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
            text = path.read_text(encoding="utf-8")
            matches = re.findall(r'^\s*\[mcp_servers\.("([^"]+)"|\x27([^\x27]+)\x27|([^\].\s]+))\]\s*$', text, re.M)
            names = [b or c or d for _, b, c, d in matches]
        except Exception:
            pass
    _CODEX_MCP_CACHE = names
    return names


def _git_common_dir_outside(cwd):
    """The shared git dir when `cwd` is in a linked worktree and that dir lies outside `cwd`, else None."""
    try:
        res = subprocess.run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-dir",
                              "--git-common-dir"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10)
        lines = res.stdout.splitlines() if res.returncode == 0 else []
        if len(lines) < 2 or not lines[0].strip() or not lines[1].strip():
            return None
        git_dir, common = Path(lines[0].strip()).resolve(), Path(lines[1].strip()).resolve()
        base = Path(cwd).resolve()
        if git_dir == common or common == base or base in common.parents:
            return None  # a normal repository (its subfolders included): nothing extra to open
        return str(common)
    except Exception:
        return None


async def _run_codex(prompt, cwd="", model="", sandbox="read-only", reasoning_effort="",
                     approve_for_me=False, timeout_seconds=300, mcp_servers="", team=False, team_worker="",
                     output_paths=None, block_network=False):
    effort = reasoning_effort or _load_config().get("codex_default_effort", "medium")
    error = _validate_arguments(model=model, sandbox=sandbox, reasoning_effort=effort)
    if error:
        return error
    resolved_cwd, error = _validate_cwd(cwd)
    if error:
        return error
    command = _resolve_codex_cmd()
    if not command:
        return {"ok": False, "error": "BINARY_NOT_FOUND", "detail": "codex CLI was not found"}
    with tempfile.TemporaryDirectory(prefix="codex_bridge_") as td:
        output_path = Path(td) / "answer.txt"
        cmd = [*command, "--disable", "plugins", "exec", "--json", "-C", resolved_cwd,
               "--skip-git-repo-check", "--ephemeral", "--color", "never", "-s", sandbox]
        keep = {name.strip() for name in mcp_servers.split(",") if name.strip()}
        all_servers = _load_config().get("codex_worker_mcp", "none") == "all"
        # Only override servers that config.toml actually defines. `-c mcp_servers.X.enabled=false`
        # for an undefined X creates a table with no command and no url, and Codex then rejects the
        # whole config with "invalid transport in `mcp_servers.X`" -- which broke every codex run
        # for a server that was removed from the config. A server that is not in the config
        # cannot be started or called, so skipping it costs no worker isolation.
        for name in sorted(_codex_mcp_names()):
            if name in {"agent-bridge", "local-llm"} or (not all_servers and name not in keep):
                cmd.extend(["-c", f"mcp_servers.{name}.enabled=false"])
        flags = (("agents.enabled=true", "features.multi_agent_v2=true") if team else
                 ("agents.enabled=false", "features.multi_agent=false", "features.multi_agent_v2=false"))
        for flag in flags:
            cmd.extend(["-c", flag])
        # One network setup for every sandbox mode. With Codex's network proxy on, read-only and
        # workspace-write want different firewall rules, and Codex re-runs its elevated Windows
        # sandbox setup (a UAC prompt) at every switch; two such runs at once break each other.
        for flag in _load_config().get("codex_extra_config", ["features.network_proxy=false"]):
            if isinstance(flag, str) and re.fullmatch(r"[A-Za-z0-9_.]+=[^\r\n]{1,200}", flag):
                cmd.extend(["-c", flag])
        if block_network and sandbox == "workspace-write":
            cmd.extend(["-c", "sandbox_workspace_write.network_access=false"])
        if sandbox == "workspace-write":
            common_dir = _git_common_dir_outside(resolved_cwd)
            if common_dir:
                cmd.extend(["--add-dir", common_dir])
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"', "-o", str(output_path)])
        if model:
            cmd.extend(["-m", model])
        if approve_for_me:
            cmd.append("--approve-for-me")
        cmd.append("-")
        res = await _run_subprocess(cmd, resolved_cwd, _worker_prompt("codex", prompt, team, team_worker),
                                    timeout_seconds, env_remove_prefixes=_strip_prefixes(), output_paths=output_paths)
        result = _process_result(res, "codex")
        result["meta"] = {"effort": effort}
        if team:
            result["meta"]["subagent_calls"] = 0
        events = _json_events(res.get("stdout", ""))
        usage, last, errors = {}, "", []
        turn_failed = False
        for event in events:
            if event.get("type") == "turn.failed":
                turn_failed = True
            if event.get("type") == "turn.completed":
                for key, value in _usage(event.get("usage") or {}, {
                    "input_tokens": "input", "output_tokens": "output",
                    "cached_input_tokens": "cache_read", "cache_write_input_tokens": "cache_write"}).items():
                    usage[key] = usage.get(key, 0) + value
            if event.get("type") in {"error", "turn.failed"}:
                value = event.get("error") or event.get("message") or ""
                errors.append(str(value.get("message") or "") if isinstance(value, dict) else str(value))
            item = event.get("item") or {}
            if event.get("type") == "item.completed":
                if team and item.get("type") == "collab_tool_call":
                    result["meta"]["subagent_calls"] += 1
                if item.get("type") == "agent_message":
                    last = str(item.get("text") or "")
                if item.get("type") == "error":
                    errors.append(str(item.get("message") or ""))
        result["usage"] = usage
        file_text = output_path.read_text(encoding="utf-8", errors="replace").strip() if output_path.is_file() else ""
        result["output"] = file_text or last or ("" if events else res.get("stdout", "").strip())
        if turn_failed or (errors and not result["output"]):
            result["ok"] = False
        if not result["ok"]:
            detail = last if res.get("error") == "TIMEOUT" and last else "; ".join(errors) or res.get("stderr") or res.get("detail")
            _failure(result, detail, res, res.get("error"), error_text="; ".join(errors))
        else:
            result["warnings"].extend(_error_warnings(errors))
        return result


async def _run_claude(prompt, cwd="", model="", permission_mode="read", effort="",
                      timeout_seconds=300, resume_session_id="", max_budget_usd=0,
                      allowed_commands="", session_id="", output_paths=None):
    session = resume_session_id or session_id or str(uuid.uuid4())
    profile = _claude_profile_dir()
    base = {"ok": False, "agent": "claude", "session_id": session,
            "meta": {"profile": profile or "orchestrator"}}
    error = _validate_arguments(model=model, permission_mode=permission_mode, effort=effort,
                                resume_session_id=resume_session_id, session_id=session)
    if error:
        return {**base, **error}
    if not profile and not _load_config().get("claude_allow_orchestrator_account", False):
        return {**base, "error": "WORKER_PROFILE_MISSING"}
    mode = {"plan": "read", "acceptEdits": "edit", "default": "manual", "": "read"}.get(permission_mode, permission_mode)
    cfg = _load_config()
    allowed = cfg.get("allowed_modes", DEFAULT_ALLOWED_MODES).get("claude", DEFAULT_ALLOWED_MODES["claude"])
    if mode not in ALLOWED_CLAUDE_MODES:
        return {**base, "error": "INVALID_MODE", "allowed": sorted(ALLOWED_CLAUDE_MODES)}
    if mode not in allowed:
        return {**base, "error": "MODE_NOT_ALLOWED", "allowed": allowed}
    resolved_cwd, error = _validate_cwd(cwd)
    if error:
        return {**base, **error}
    binary = _resolve_claude()
    if not binary:
        return {**base, "error": "BINARY_NOT_FOUND"}
    # Web tools are on in every mode: a headless -p run denies any tool that is not pre-allowed, so
    # WebSearch/WebFetch must be both offered (--tools) and allowed (--allowedTools).
    web = [] if cfg.get("claude_web_tools", True) is False else ["WebSearch", "WebFetch"]
    tools = cfg.get("claude_tools", {"read": "Read,Grep,Glob,Bash", "write": "Read,Grep,Glob,Bash,Edit,Write"})
    offered = tools.get("read" if mode == "read" else "write",
                        "Read,Grep,Glob,Bash" if mode == "read" else "Read,Grep,Glob,Bash,Edit,Write")
    offered = ",".join(dict.fromkeys([t for t in offered.split(",") if t.strip()] + web))
    output_format = "json" if cfg.get("claude_output_format", "stream-json") == "json" else "stream-json"
    cmd = [binary, "-p", "--output-format", output_format] + (["--verbose"] if output_format == "stream-json" else [])
    cmd += ["--permission-mode", {"read": "dontAsk", "edit": "acceptEdits"}.get(mode, mode), "--tools", offered]
    allowed_tools = (["Read", "Grep", "Glob"] if mode == "read" else []) + web
    for prefix in allowed_commands.split(","):
        if prefix.strip():
            allowed_tools.extend([f"Bash({prefix.strip()})", f"Bash({prefix.strip()} *)"])
    if allowed_tools:
        cmd.extend(["--allowedTools", ",".join(allowed_tools)])
    cmd.extend(["--disallowedTools", ",".join(CLAUDE_DENY_RULES)])
    cmd.extend(["--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}}),
                "--setting-sources", str(cfg.get("claude_setting_sources", "user")),
                "--append-system-prompt", DELEGATION_GUARD_HEADER,
                "--resume" if resume_session_id else "--session-id", session])
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    budget = max_budget_usd if max_budget_usd > 0 else cfg.get("claude_max_budget_usd", 0)
    if budget:
        cmd.extend(["--max-budget-usd", str(budget)])
    extra, remove = _claude_worker_env()
    res = await _run_subprocess(cmd, resolved_cwd, prompt, timeout_seconds,
                                env_extra=extra, env_remove_prefixes=remove, output_paths=output_paths)
    result = _parse_claude_output(res)
    result["session_id"] = result.get("session_id") or session
    if _same_claude_account():
        result.setdefault("warnings", []).append("worker profile is logged in to the orchestrator's own account")
    return result


BUDGET_DEPARTMENTS = ("codex", "antigravity", "claude")
_BUDGET_TASKS: set = set()


def _budget_paths():
    data = _data_dir()
    return data / "budget_state.json", data / "quota_history.jsonl"


def _budget_readers():
    """Reader callables for every department that can be read; used by the server and budget.main()."""
    readers = {}
    env = _child_env(None, _strip_prefixes())
    agy = _resolve_agy()
    if agy:
        readers["antigravity"] = lambda: budget.read_antigravity([agy], env, kill=_kill_tree_sync)
    codex = _resolve_codex_cmd()
    if codex:
        readers["codex"] = lambda: budget.read_codex(codex, env, kill=_kill_tree_sync)
    claude = _resolve_claude()
    if claude and _claude_profile_dir() and not _same_claude_account():  # never read the orchestrator's own account
        extra, remove = _claude_worker_env()
        claude_env = _child_env(extra, remove)
        cwd = str(_data_dir())
        readers["claude"] = lambda: budget.read_claude([claude], claude_env, cwd, kill=_kill_tree_sync)
    return readers


def _budget_state():
    """Stored quota snapshots only (a file read, no process)."""
    try:
        state = budget.load_state(_budget_paths()[0], time.time())
        if not _claude_profile_dir():
            state.pop("claude", None)
        return state
    except Exception:
        return {}


def _budget_report(state=None, own=None, agy_models=None):
    """agy_models: the model ids agy accepts; the Antigravity pick names none of the others."""
    return budget.build_report(_budget_state() if state is None else state, own, time.time(), _load_config(),
                               agy_models)


def _schedule_budget_refresh(agent):
    """Fire-and-forget refresh of one department after its delegation; never raises."""
    try:
        if agent not in BUDGET_DEPARTMENTS:
            return
        loop = asyncio.get_running_loop()

        async def run():
            try:
                state_path, history_path = _budget_paths()
                await asyncio.to_thread(budget.refresh, _budget_readers(), state_path, history_path,
                                        time.time(), force=True, only=[agent])
            except Exception:
                pass
        task = loop.create_task(run())
        _BUDGET_TASKS.add(task)
        task.add_done_callback(_BUDGET_TASKS.discard)
    except Exception:
        pass


_STALE_TASK = None
FAILED_READ_BACKOFF = 600  # seconds before plan_dispatch/run_dispatch/bridge_status retry a failed read
STALE_REFRESH_BOUND = 25  # seconds; plan_dispatch/run_dispatch never wait longer than this for readers
STALE_NOTE = ("levels older than 15 minutes; refreshing in the background, "
              "plan_dispatch refreshes before routing")


def _stale_departments():
    """Readable departments whose stored snapshot is missing or older than budget.STALE_SECONDS."""
    try:
        readers = _budget_readers()
    except Exception:
        return []
    fresh = _budget_state()
    now = time.time()
    try:
        raw = budget._load_raw(_budget_paths()[0])
    except Exception:
        raw = {}

    def backed_off(name):  # a failed read is not retried for FAILED_READ_BACKOFF seconds
        entry = raw.get(name)
        checked = budget._num(entry.get("checked_at")) if isinstance(entry, dict) else None
        return bool(isinstance(entry, dict) and entry.get("error") and checked is not None
                    and 0 <= now - checked < FAILED_READ_BACKOFF)
    return [name for name in BUDGET_DEPARTMENTS
            if name in readers and name not in fresh and not backed_off(name)]


async def _refresh_stale_budget(bound=None):
    """Re-read stale or missing departments (cache rules unchanged), waiting at most `bound` seconds.
    A failed or hung reader leaves that department unknown; never raises."""
    try:
        stale = _stale_departments()
        if not stale:
            return
        state_path, history_path = _budget_paths()
        await asyncio.wait_for(
            asyncio.to_thread(budget.refresh, _budget_readers(), state_path, history_path, time.time(),
                              force=False, only=stale),
            timeout=STALE_REFRESH_BOUND if bound is None else bound)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise


def _schedule_stale_refresh(stale, force=False):
    """One fire-and-forget refresh of the stale departments; skipped while one is already running."""
    try:
        global _STALE_TASK
        if not stale or (_STALE_TASK is not None and not _STALE_TASK.done()):
            return False
        loop = asyncio.get_running_loop()

        async def run():
            try:
                state_path, history_path = _budget_paths()
                await asyncio.to_thread(budget.refresh, _budget_readers(), state_path, history_path,
                                        time.time(), force=force, only=list(stale))
            except Exception:
                pass
        task = loop.create_task(run())
        _STALE_TASK = task
        _BUDGET_TASKS.add(task)
        task.add_done_callback(_BUDGET_TASKS.discard)
        return True
    except Exception:
        return False


def _budget_when(until):
    try:
        return datetime.fromisoformat(until).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "later"


def _antigravity_pick(report):
    dep = report["departments"].get("antigravity") or {}
    return dep.get("pick") if dep.get("groups") else None


def _budget_check(prepared, report):
    """-> (refusal text or None, warning or None) from stored state."""
    agent = prepared["agent"]
    dep = (report.get("departments") or {}).get(agent)
    if not dep:
        return None, None
    if agent == "antigravity":
        if not dep.get("groups"):
            return None, None
        groups = _load_config().get("antigravity_groups") or budget.DEFAULT_GROUPS
        chosen = prepared.get("selected_model") or prepared.get("model")
        group = budget._model_group(chosen, groups)
        level = dep["groups"].get(group) if group else None
        if level == "blocked":
            others = [m for m in dict.fromkeys(dep["pick"].values()) if m != chosen]
            if not any(budget._model_group(m, groups) is None or
                       dep["groups"].get(budget._model_group(m, groups), "unknown") in budget.USABLE
                       for m in others):
                return f"antigravity budget is used up until {_budget_when(dep.get('until'))}: {dep['why']}", None
        elif level == "save":
            why = dep["why"] if dep["why"].startswith(f"{group}:") else f"{group}: save"
            return None, f"BUDGET: {why}"
        return None, None
    if dep["level"] == "blocked":
        return f"{agent} budget is used up until {_budget_when(dep.get('until'))}: {dep['why']}", None
    if dep["level"] == "save":
        return None, f"BUDGET: {dep['why']}"
    return None, None


def _antigravity_model(model, available=None):
    """available: model ids agy accepts; a configured model it does not offer is skipped."""
    if model:
        return model
    cooldowns = _load_cooldowns()
    models = _load_config().get("antigravity_models", [])
    if isinstance(models, list):
        return next((str(m) for m in models if m and f"antigravity:{m}" not in cooldowns
                     and (not available or str(m) in available)), "")
    return ""


AGY_MODELS_TTL_SECONDS = 3600
_AGY_MODELS = {"at": 0.0, "failed_at": 0.0, "ids": None, "labels": {}}


def _parse_agy_models(text):
    """`agy models` prints a header line, then "<id>\\t<label>" per model."""
    ids, labels = [], {}
    for line in (text or "").splitlines():
        parts = [part.strip() for part in line.split("\t")]
        if len(parts) >= 2 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}", parts[0]):
            ids.append(parts[0])
            labels[parts[1].lower()] = parts[0]
    return ids, labels


def _agy_models(refresh=False):
    """-> the model ids the installed agy accepts, or None when unknown.
    Cached an hour in memory and in data/agy_models.json (keyed to the binary, so an update re-reads it);
    after a failed read the last known list, if any, is used for five minutes."""
    now = time.time()
    memo = _AGY_MODELS
    if not refresh and ((memo["ids"] and now - memo["at"] < AGY_MODELS_TTL_SECONDS)
                        or now - memo["failed_at"] < 300):
        return memo["ids"]
    binary = _resolve_agy()
    if not binary:
        return memo["ids"]
    try:
        key = f"{binary}|{Path(binary).stat().st_mtime_ns}"
    except OSError:
        key = binary
    path = _data_dir() / "agy_models.json"
    if not refresh:
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            if stored.get("key") == key and now - float(stored["at"]) < AGY_MODELS_TTL_SECONDS and stored.get("ids"):
                memo.update(at=float(stored["at"]), ids=[str(m) for m in stored["ids"]],
                            labels=dict(stored.get("labels") or {}))
                return memo["ids"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    try:
        res = subprocess.run([binary, "models"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=30,
                             creationflags=subprocess_create_no_window(), env=_child_env(None, _strip_prefixes()))
        ids, labels = _parse_agy_models(res.stdout) if res.returncode == 0 else ([], {})
    except Exception:
        ids, labels = [], {}
    if not ids:
        memo["failed_at"] = now
        return memo["ids"]
    memo.update(at=now, failed_at=0.0, ids=ids, labels=labels)
    try:
        _atomic_json(path, {"key": key, "at": now, "ids": ids, "labels": labels})
    except Exception:
        pass
    return ids


def _agy_model_id(model):
    """Accept a model's id in any case or its label ("Gemini 4 Neon (High)"); -> the id agy expects."""
    text = str(model or "").strip()
    ids = _AGY_MODELS["ids"] or []
    if not text or text in ids:
        return text
    lowered = text.lower()
    return next((known for known in ids if known.lower() == lowered), _AGY_MODELS["labels"].get(lowered, text))


async def _load_agy_models(agent, params):
    """Read the model list off the event loop before _prepare uses it; refresh once for an unknown model."""
    if str(agent or "").strip().lower() not in ("antigravity", "agy", "gemini"):
        return
    try:
        ids = await asyncio.to_thread(_agy_models)
        model = _agy_model_id(params.get("model") if isinstance(params, dict) else "")
        if ids and model and model not in ids:
            await asyncio.to_thread(_agy_models, True)
    except Exception:
        pass


def _drive_roots():
    if os.name != "nt":
        return ["/"]
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        mask = 0
    return [f"{chr(65 + index)}:/" for index in range(26) if mask >> index & 1] or ["C:/"]


AGY_PRIVATE = (".claude*", ".codex", ".gemini", ".ssh", ".aws", ".azure", ".kube", ".docker", ".gnupg",
               ".git-credentials", ".netrc", ".npmrc", ".pypirc", ".config/gh")


def _agy_private_paths():
    """Credential stores and other agents' data that Antigravity may neither read nor write."""
    home = Path.home()
    paths = []
    for pattern in AGY_PRIVATE:
        try:
            paths.extend(sorted(home.glob(pattern)) if "*" in pattern else [home / pattern])
        except OSError:
            pass
    if os.environ.get("APPDATA"):
        paths.append(Path(os.environ["APPDATA"]) / "Claude")
    extra = _load_config().get("antigravity_private_paths") or []
    if isinstance(extra, list):
        paths.extend(Path(str(item)).expanduser() for item in extra if item)
    found = []
    for path in paths:
        try:
            if path.exists():
                found.append(path.as_posix())
        except OSError:
            pass
    return list(dict.fromkeys(found))


def _agy_read_denies(private):
    """Read-deny paths: `private`, except that ~/.gemini is replaced by its entries and
    ~/.gemini/antigravity-cli by its entries other than brain, where agy spills large tool outputs and
    reads them back. If either folder cannot be listed, all of ~/.gemini stays denied."""
    gemini = (Path.home() / ".gemini").as_posix()
    if gemini not in private:
        return list(private)
    try:
        inner = Path(gemini)
        entries = []
        for child in sorted(inner.iterdir()):
            if child.name == "antigravity-cli":
                entries.extend(sub.as_posix() for sub in sorted(child.iterdir()) if sub.name != "brain")
            else:
                entries.append(child.as_posix())
    except OSError:
        return list(private)
    return [path for path in private if path != gemini] + entries


def _agy_settings():
    """Permission rules for a headless agy run, which ends its turn at the first call that needs approval.
    Reads are allowed on every drive (writes stay where the mode puts them: nowhere in plan, the working
    folder in accept-edits); commands and MCP tools are denied by rule, which agy reports to the model
    without ending the turn; private folders and a workspace .env stay closed."""
    private = _agy_private_paths()
    web = str(_load_config().get("antigravity_web_fetch_server", "web-fetch") or "")
    deny = ["command(*)", "mcp(agent-bridge/*)", "mcp(local-llm/*)", "read_file(.env)"]
    # A blanket mcp(*) deny would also block the web-fetch server (agy's search_web cannot open pages),
    # so every other configured server is denied by name instead.
    others = [name for name in _agy_mcp_servers() if name != web]
    deny += [f"mcp({name}/*)" for name in others] if web else ["mcp(*)"]
    deny += [f"read_file({path})" for path in _agy_read_denies(private)]
    deny += [f"write_file({path})" for path in private]
    allow = [f"read_file({root})" for root in _drive_roots()] + ([f"mcp({web}/*)"] if web else [])
    return {"permissions": {"allow": allow, "deny": list(dict.fromkeys(deny))}}


_AGY_MCP_CACHE = [0.0, None]


def _agy_mcp_servers():
    """Names of the MCP servers agy has configured (cached 5 minutes). On failure, fall back to a deny-all
    marker so the caller cannot accidentally open every server."""
    now = time.time()
    if _AGY_MCP_CACHE[1] is not None and now - _AGY_MCP_CACHE[0] < 300:
        return _AGY_MCP_CACHE[1]
    names = None
    binary = _resolve_agy()
    if binary:
        try:
            res = subprocess.run([binary, "mcp", "list"], stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=20)
            if res.returncode == 0:
                lines = [line.split() for line in res.stdout.splitlines()[1:] if line.strip()]
                names = [parts[0] for parts in lines if parts]
        except (OSError, subprocess.SubprocessError):
            names = None
    if names is None:
        return ["*"]  # unknown: deny mcp(*/*) style below keeps everything closed except the web server
    _AGY_MCP_CACHE[:] = [now, names]
    return names


def _serena_root(cwd):
    """Where serena's --project-from-cwd keeps .serena: the nearest folder with .git or .serena/project.yml."""
    try:
        current = Path(cwd).resolve()
        for folder in (current, *current.parents):
            if (folder / ".serena" / "project.yml").is_file() or (folder / ".git").exists():
                return folder
    except (OSError, RuntimeError):
        pass
    return None


def _serena_holders(folder):
    live = []
    for path in folder.glob("*.holder"):
        try:
            pid = int(path.read_text(encoding="utf-8").strip() or 0)
        except (OSError, ValueError):
            pid = 0
        if _pid_alive(pid):
            live.append(path)
        else:
            path.unlink(missing_ok=True)  # left by a crashed bridge
    return live


def _serena_claim(cwd, run_id):
    """Before an agy run: note whether .serena already exists where serena would create it.
    Marker files under data/serena let overlapping runs, also from other bridge processes, agree."""
    try:
        root = _serena_root(cwd)
        if root is None:
            return None
        folder = _data_dir() / "serena" / hashlib.sha256(_normal_path(root).encode("utf-8")).hexdigest()[:16]
        folder.mkdir(parents=True, exist_ok=True)
        if not _serena_holders(folder) and not (root / ".serena").exists():
            (folder / "created").write_text(str(root), encoding="utf-8")
        holder = folder / f"{run_id}.holder"
        holder.write_text(str(os.getpid()), encoding="utf-8")
        return {"root": root, "folder": folder, "holder": holder}
    except Exception:
        return None


async def _serena_release(claim):
    """After the run: remove .serena when the bridge's runs created it and no other run there is still going."""
    if not claim:
        return None
    target = claim["root"] / ".serena"
    try:
        claim["holder"].unlink(missing_ok=True)
        if _serena_holders(claim["folder"]) or not (claim["folder"] / "created").exists():
            return None

        def writable(func, path, _info):
            os.chmod(path, 0o666)
            func(path)
        for _ in range(8):
            if not target.exists():
                break
            try:
                shutil.rmtree(target, onerror=writable)
            except OSError:
                await asyncio.sleep(0.25)  # serena or a language server may still hold a file
        if target.exists():
            return f"SERENA_LEFTOVER: could not remove {target}; the next run there retries"
        (claim["folder"] / "created").unlink(missing_ok=True)
        return None
    except Exception as exc:
        return f"SERENA_LEFTOVER: cleanup of {target} failed: {type(exc).__name__}: {exc}"


def _merge_agy(first, second):
    """Join a cut-short run and its resumed turn into one result."""
    merged = dict(second)
    usage = dict(first.get("usage") or {})
    for key, value in (second.get("usage") or {}).items():
        usage[key] = usage.get(key, 0) + value
    merged["usage"] = usage
    merged["warnings"] = list(dict.fromkeys((first.get("warnings") or []) + (second.get("warnings") or [])))
    merged["duration_seconds"] = round(first.get("duration_seconds", 0) + second.get("duration_seconds", 0), 3)
    merged["meta"] = {**(second.get("meta") or {}), "resumed": (first.get("meta") or {}).get("resumed", 0) + 1}
    for key in ("_refused", "_denied"):
        merged[key] = list(dict.fromkeys((first.get(key) or []) + (second.get(key) or [])))
    return merged


AGY_STOP_RESUME_NOTE = ("Your previous turn stopped before its final answer. Finish the task and give the final "
                        "answer in the requested format.")
AGY_STOP_WARNING = "RESUMED: agy stopped without a result event; resumed once"


def _agy_stopped(result):
    """True when agy exited without a result event: no timeout, no cancel, a conversation to resume."""
    return bool(result.get("_no_result") and result.get("session_id") and not result.get("ok")
                and result.get("error") == "WORKER_ERROR")


def _agy_resume_skipped(result, time_left):
    """Why a run that stopped without a result event is not resumed; empty when no resume was due."""
    if not (result.get("_no_result") and result.get("session_id") and not result.get("ok")):
        return ""
    if result.get("error") != "WORKER_ERROR":
        return f"RESUME_SKIPPED: agy stopped without a result event; not resumed because of {result.get('error')}"
    if time_left < 30:
        return (f"RESUME_SKIPPED: agy stopped without a result event; not resumed because only "
                f"{max(0, int(time_left))}s of the job's time were left")
    return ""


def _agy_resume_message(calls, mode):
    finish = ("end your turn with a short summary of what you changed" if mode == "accept-edits"
              else "end your turn with the complete answer as your final message")
    return (f"Your last turn ended before you answered, because this run cannot approve these calls: "
            f"{', '.join(calls)[:800]}. Do not retry them or work around them. Finish the task with what you "
            f"already have and what you can still read, and {finish}.")


async def _run_antigravity(prompt, cwd="", model="", mode="plan", effort="",
                           timeout_seconds=300, resume_session_id="", team=False, team_worker="",
                           output_paths=None):
    model = _antigravity_model(model)
    error = _validate_arguments(model=model, mode=mode, effort=effort, resume_session_id=resume_session_id)
    if error:
        return error
    resolved_cwd, error = _validate_cwd(cwd)
    if error:
        return error
    binary = _resolve_agy()
    if not binary:
        return {"ok": False, "error": "BINARY_NOT_FOUND"}
    base = [binary, "--mode", mode, "--output-format", "stream-json", "--add-dir", resolved_cwd,
            "--settings", json.dumps(_agy_settings(), ensure_ascii=False)]
    if model:
        base.extend(["--model", model])
    if effort:
        base.extend(["--effort", effort])
    try:
        resumes = max(0, int(_load_config().get("antigravity_resume_on_refusal", 1)))
    except (TypeError, ValueError):
        resumes = 1
    started = time.monotonic()
    claim = _serena_claim(resolved_cwd, uuid.uuid4().hex)
    result, cleanup = None, None
    stop_resumes, stopped_once = 1, False
    try:
        text, conversation = _worker_prompt("antigravity", prompt, team, team_worker, mode), resume_session_id
        while True:
            left = timeout_seconds - (time.monotonic() - started)
            cmd = base + ["--print-timeout", f"{max(10, int(left))}s"]
            if conversation:
                cmd.extend(["--conversation", conversation])
            current = _parse_agy_output(await _run_subprocess(cmd, resolved_cwd, text, max(10, left) + 15,
                                                              env_remove_prefixes=_strip_prefixes(),
                                                              output_paths=output_paths))
            if stopped_once:
                # The resumed run's result is the job's result; the first run's streamed text is not.
                result = dict(result, warnings=[w for w in result.get("warnings") or []
                                                if not str(w).startswith("PARTIAL_OUTPUT")])
            result = current if result is None else _merge_agy(result, current)
            if stopped_once:
                stopped_once = False
                result.setdefault("warnings", []).append(AGY_STOP_WARNING)
                # A resumed turn that exits with no answer and no refused call stopped again too.
                silent = current.get("ok") and not str(current.get("output") or "").strip() \
                    and not (current.get("_refused") or current.get("_denied"))
                if _agy_stopped(current) or silent:
                    how = "stopped again" if _agy_stopped(current) else "ended the resumed turn with no answer"
                    result.update(ok=False, error="WORKER_ERROR", detail=(
                        f"agy stopped without a result event, and {how} after the bridge resumed "
                        f"conversation {conversation} once; last detail: "
                        f"{str(current.get('detail') or current.get('_stderr') or '')[:300]}"))
            # agy exited mid-turn without a result event: resume the same conversation once.
            elif _agy_stopped(current) and stop_resumes > 0 \
                    and timeout_seconds - (time.monotonic() - started) >= 30:
                stop_resumes -= 1
                stopped_once = True
                conversation, text = current["session_id"], AGY_STOP_RESUME_NOTE
                continue
            elif stop_resumes > 0 and (skipped := _agy_resume_skipped(
                    current, timeout_seconds - (time.monotonic() - started))):
                result.setdefault("warnings", []).append(skipped)
            # A call that needed approval ended the turn with no answer; ask once more in the same conversation.
            calls = current.get("_refused") or current.get("_denied")
            cut_short = current.get("ok") and not str(current.get("output") or "").strip() and calls
            if not cut_short or resumes <= 0 or not current.get("session_id") \
                    or timeout_seconds - (time.monotonic() - started) < 30:
                break
            resumes -= 1
            conversation, text = current["session_id"], _agy_resume_message(calls, mode)
    finally:
        cleanup = await _serena_release(claim)
    if cleanup:
        result.setdefault("warnings", []).append(cleanup)
    if result.get("ok") and not str(result.get("output") or "").strip():
        calls = result.get("_refused") or result.get("_denied")
        resumed = (result.get("meta") or {}).get("resumed", 0)
        if calls:
            result.update(ok=False, error="PERMISSION_DENIED", detail=(
                "agy ended the turn without an answer because a headless run cannot approve: "
                + ", ".join(calls)[:600] + (f" (also after {resumed} resumed turn(s))" if resumed else "")
                + ". Ask for work that needs no such call, or give it to another department."))
        else:
            result["detail"] = ("agy reported success but its final message was empty"
                                + (f"; stderr: {result['_stderr']}" if result.get("_stderr") else ""))
    return result


def _agy_quota():
    global _AGY_QUOTA_CACHE
    now = time.time()
    if now - _AGY_QUOTA_CACHE[0] < 300:
        return _AGY_QUOTA_CACHE[1]
    quota = None
    try:
        binary = _resolve_agy()
        if binary:
            res = subprocess.run([binary, "-p", "/quota", "--output-format", "json"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=20,
                                 creationflags=subprocess_create_no_window(),
                                 env=_child_env(None, _strip_prefixes()))
            parsed = _extract_last_json_object(res.stdout) or {}
            groups = parsed.get("command", {}).get("data", {}).get("groups", [])
            if res.returncode == 0:
                quota = [{"group": group.get("name"), "window": bucket.get("window"),
                          "remaining_pct": round(bucket.get("remaining_fraction", 0) * 100, 1),
                          "resets": bucket.get("reset_time")}
                         for group in groups for bucket in group.get("buckets", [])]
    except Exception:
        pass
    _AGY_QUOTA_CACHE = (now, quota)
    return quota


def _data_dir():
    path = Path(os.environ.get("AGENT_BRIDGE_DATA_DIR") or _load_config().get("data_dir") or PROJECT_DIR / "data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_cooldowns(*, for_write=False):
    try:
        data = json.loads(_read_state(_data_dir() / "cooldowns.json"))
        now = time.time()
        return {key: value for key, value in data.items()
                if isinstance(value, dict) and isinstance(value.get("until"), (int, float)) and value["until"] > now}
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            return {}
        if for_write:
            raise
        print(f"agent-bridge: cooldowns read failed: {exc}", file=sys.stderr)
        return {}
    except Exception:
        return {}


def _permission_retry(operation):
    deadline = time.monotonic() + 1
    while True:
        try:
            return operation()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _read_state(path):
    return _permission_retry(lambda: path.read_text(encoding="utf-8"))


@contextmanager
def _disk_guard(name):
    with _file_lock(_data_dir() / f".{name}.guard", time.monotonic() + 5, name):
        yield


def _cooldown_key(prepared):
    agent = prepared.get("agent")
    if agent == "antigravity":
        model = prepared.get("selected_model") or prepared.get("model")
        # A default CLI choice cannot safely identify a model-specific quota.
        return f"antigravity:{model}" if model else None
    return agent if agent in {"claude", "codex"} else None


def _update_cooldown(prepared, result):
    key = _cooldown_key(prepared)
    if not key or (not result.get("ok") and result.get("error") not in {"QUOTA_EXHAUSTED", "AUTH_REQUIRED"}):
        return
    try:
        with _disk_guard("cooldowns"):
            data = _load_cooldowns(for_write=True)
            if result.get("ok"):
                data.pop(key, None)
            else:
                now = time.time()
                kind = "quota" if result["error"] == "QUOTA_EXHAUSTED" else "auth"
                default = 30 if kind == "quota" else 10
                minutes = _load_config().get("cooldown_minutes", {}).get(kind, default)
                text = result.get("_cooldown_text") or result.get("detail", "")
                until = _reset_time(text, now) or now + float(minutes) * 60
                data[key] = {"until": until, "reason": result["error"],
                             "detail": str(result.get("detail") or text)[-200:], "set_at": now}
            _atomic_json(_data_dir() / "cooldowns.json", data)
    except Exception as exc:
        _report_state_write(exc, "cooldowns")


def _cooldown_refusal(prepared):
    key = _cooldown_key(prepared)
    value = _load_cooldowns().get(key)
    if value:
        until = datetime.fromtimestamp(value["until"]).strftime("%Y-%m-%d %H:%M")
        return f"{key} is cooling down until {until} ({value.get('reason', '')}: {value.get('detail', '')}). Use another worker, or set_cooldown('{key}', 0) to try now."
    return None


TASK_KEYS = {
    "agent", "prompt", "prompt_file", "id", "cwd", "model", "mode", "permission_mode",
    "sandbox", "effort", "reasoning_effort", "timeout_seconds", "approve_for_me",
    "resume_session_id", "max_budget_usd",
    "allowed_commands", "mcp_servers", "team",
}


def _write_capable(agent, mode):
    return mode != {"codex": "read-only", "claude": "read", "antigravity": "plan"}.get(agent)


class _PreparedCall(dict):
    """Validated call, reusable by a background runner without rereading prompt_file."""


def _prepare(agent, prompt, params, *, delegation_id=None, guard=True):
    agent = str(agent or "").strip().lower()
    agent = {"agy": "antigravity", "gemini": "antigravity"}.get(agent, agent)
    prepared = _PreparedCall({
        "id": delegation_id or uuid.uuid4().hex[:10], "agent": agent,
        "model": str(params.get("model") or ""), "mode": "", "prompt": str(prompt or ""),
        "cwd": str(params.get("cwd") or ""), "warnings": [], "params": {},
    })
    def fail(error, detail="", **extra):
        return {**prepared, "ok": False, "error": error, "detail": detail, **extra}
    if agent not in DEFAULT_ALLOWED_MODES:
        return fail("UNKNOWN_AGENT")
    team = params.get("team", False)
    if not isinstance(team, bool):
        return fail("INVALID_ARGUMENT", "team must be a boolean")
    if team and agent not in TEAM_DEFAULTS:
        return fail("INVALID_ARGUMENT", "team mode exists only for codex and antigravity")
    prepared["team"] = team
    # The ids agy accepts (None when unknown); _load_agy_models has already read them off the event loop.
    available = _agy_models() if agent == "antigravity" else None
    report = _budget_report(agy_models=available) if agent in BUDGET_DEPARTMENTS else None
    if agent in BUDGET_DEPARTMENTS:
        try:  # a blocked level whose reset time has passed is stale: re-read it in the background
            raw = budget._load_raw(_budget_paths()[0]).get(agent)
            if isinstance(raw, dict) and raw.get("ok") and budget.expired_blocked(raw, time.time()):
                _schedule_stale_refresh([agent], force=True)
        except Exception:
            pass
    pick = _antigravity_pick(report) if agent == "antigravity" else None
    if team:
        prepared["team_worker"] = _team_models(agent, _load_config(), available)["worker"]
    if not prepared["model"]:
        if team:
            prepared["model"] = _team_models(agent, _load_config(), available)["head"]
            if pick:
                prepared["model"] = pick["team_head"]
                prepared["team_worker"] = pick["team_worker"]
        elif pick:
            prepared["model"] = pick["single"]
        elif agent == "codex":
            prepared["model"] = _load_config().get("codex_default_model", "")
    if agent == "antigravity":
        prepared["model"] = _agy_model_id(prepared["model"])
    if agent == "claude":
        prepared["session_id"] = str(params.get("resume_session_id") or uuid.uuid4())
    argument_error = _validate_arguments(model=prepared["model"], **{field: params.get(field) for field in
        ("effort", "reasoning_effort", "mode", "permission_mode", "sandbox", "resume_session_id")})
    if argument_error:
        return fail(argument_error["error"], argument_error["detail"])
    prompt_file = params.get("prompt_file")
    if prompt_file:
        try:
            path = Path(prompt_file)
            if not path.is_absolute() or path.stat().st_size > 200000:
                raise ValueError("prompt_file must be an absolute file of at most 200000 bytes")
            text = path.read_bytes()
            if len(text) > 200000:
                raise ValueError("prompt_file exceeds 200000 bytes")
            prepared["prompt"] += ("\n\n" if prepared["prompt"] else "") + text.decode("utf-8", errors="replace")
        except (OSError, ValueError, TypeError) as exc:
            return fail("PROMPT_FILE_INVALID", str(exc))
    prepared["prompt"] = prepared["prompt"].replace("\x00", "")
    if not prepared["prompt"].strip():
        return fail("EMPTY_PROMPT")
    # Only the caller's own text (prompt, prompt_file, cwd) is scanned, never the bridge's headers.
    if guard and agent in PRIVATE_BLOCKED_AGENTS:
        reason = secrets_guard.scan_direct(prepared["prompt"], prepared["cwd"], check_folder=False)
        if reason:
            return fail("PRIVATE_DATA", secrets_guard.refusal(reason))
    unknown = sorted(set(params) - TASK_KEYS)
    if unknown:
        prepared["warnings"].append(f"ignored unknown keys: {unknown}")
    p = prepared["params"]
    defaults = {"timeout_seconds": 300, "max_budget_usd": 0.0, "approve_for_me": False,
                "effort": "", "resume_session_id": "",
                "allowed_commands": "", "mcp_servers": ""}
    for field, default in defaults.items():
        value = params.get(field)
        if field == "effort":
            value = value or params.get("reasoning_effort")
        if value is None or value == "":
            value = default
        try:
            if field == "timeout_seconds":
                value = max(1, int(value))
            elif field == "max_budget_usd":
                value = float(value)
            elif field == "approve_for_me":
                if not isinstance(value, bool):
                    if str(value).lower() not in {"true", "false", "0", "1"}:
                        raise ValueError("expected boolean")
                    value = str(value).lower() in {"true", "1"}
            else:
                value = str(value)
        except (TypeError, ValueError, OverflowError):
            return fail("INVALID_TASK", f"Invalid field: {field}")
        p[field] = value
    depth = _check_depth()
    if depth:
        return fail(depth["error"], depth.get("message", ""))
    default_mode = {"codex": "read-only", "claude": "read", "antigravity": "plan"}[agent]
    mode = params.get("mode") or params.get("permission_mode") or params.get("sandbox") or default_mode
    mode = str(mode).strip()
    if agent == "claude":
        mode = {"plan": "read", "acceptEdits": "edit", "default": "manual"}.get(mode, mode)
    valid = {"codex": ALLOWED_CODEX_SANDBOXES, "claude": ALLOWED_CLAUDE_MODES,
             "antigravity": ALLOWED_AGY_MODES}[agent]
    prepared["mode"] = mode
    if mode not in valid:
        return fail("INVALID_MODE", allowed=sorted(valid))
    allowed = _load_config().get("allowed_modes", DEFAULT_ALLOWED_MODES).get(agent, DEFAULT_ALLOWED_MODES[agent])
    if mode not in allowed:
        return fail("MODE_NOT_ALLOWED", allowed=allowed)
    if agent == "antigravity":
        prepared["selected_model"] = _antigravity_model(prepared["model"], available)
        chosen = prepared["selected_model"]
        if available and chosen and chosen not in available:
            return fail("INVALID_MODEL", f"agy does not offer {chosen}; use one of the allowed models",
                        allowed=available)
    cooldown = _cooldown_refusal(prepared)
    if cooldown:
        return fail("COOLDOWN", cooldown)
    if report is not None:
        refusal, warning = _budget_check(prepared, report)
        if refusal:
            return fail("COOLDOWN", refusal)
        if warning:
            prepared["warnings"].append(warning)
    write = _write_capable(agent, mode)
    if write and not prepared["cwd"].strip():
        return fail("CWD_REQUIRED")
    cwd, error = _validate_cwd(prepared["cwd"])
    if error:
        return fail(error["error"], error.get("detail", ""))
    prepared["cwd"] = cwd
    if guard and agent in PRIVATE_BLOCKED_AGENTS:  # cwd is already the effective folder
        reason = secrets_guard.find_env_file(cwd)
        if reason:
            return fail("PRIVATE_DATA", secrets_guard.refusal(f"cwd: {reason}"))
    path = Path(cwd)
    home = Path.home().resolve()
    broad = path == home or path == Path(path.anchor)
    sensitive = any(path == home / name or home / name in path.parents
                    for name in (".claude", ".claude-pro", ".claude-worker", ".codex", ".gemini"))
    if write and (broad or sensitive):
        return fail("CWD_NOT_ALLOWED")
    if not write and broad:
        prepared["warnings"].append("cwd is the home folder or a drive root; pass the project folder")
    if agent == "claude" and not _claude_profile_dir() and not _load_config().get("claude_allow_orchestrator_account", False):
        return fail("WORKER_PROFILE_MISSING")
    return prepared


def _finalize(prepared, result, started):
    result = dict(result)
    for key in ("id", "agent", "model", "mode", "cwd"):
        result[key] = prepared.get(key, "")
    result["model"] = result["model"] or "default"
    if prepared.get("session_id") and not result.get("session_id"):
        result["session_id"] = prepared["session_id"]
    if isinstance(result.get("usage"), dict):
        result["usage"] = {key: value for key, value in result["usage"].items()
                           if key in {"input", "output", "cache_read", "cache_write", "cost_usd"}
                           and isinstance(value, (int, float))}
    if isinstance(result.get("meta"), dict):
        meta_keys = {"num_turns", "status", "finished_reason", "tokens_per_sec", "done_reason",
                     "thinking_chars", "permission_denials", "effort", "profile", "tool_calls", "subagent_calls",
                     "resumed"}
        result["meta"] = {key: value for key, value in result["meta"].items()
                          if key in meta_keys and value is not None}
    if prepared.get("team"):
        result.setdefault("meta", {})["team"] = True
    result["output"] = str(result.get("output") or "")
    result["ok"] = bool(result.get("ok"))
    result["error"] = result.get("error") if not result["ok"] else None
    result["duration_seconds"] = round(time.monotonic() - started, 3)
    warnings = prepared.get("warnings", []) + result.get("warnings", [])
    if not result["ok"] and not result["error"]:
        result["error"] = "WORKER_ERROR"
    if result["ok"] and not result["output"].strip():
        if _write_capable(prepared["agent"], prepared["mode"]):
            warnings.append("EMPTY_OUTPUT: the worker returned no text; trust files_changed, not the status")
        else:
            result.update(ok=False, error="EMPTY_OUTPUT")
    if warnings:
        result["warnings"] = list(dict.fromkeys(warnings))
    if result.get("detail"):
        result["detail"] = str(result["detail"])[-1500:]
    if prepared.get("waited_seconds", 0) >= 0.5:
        result["waited_seconds"] = prepared["waited_seconds"]
    _cap_output(result)
    required = {"ok", "id", "agent", "model", "mode", "output", "error", "duration_seconds"}
    allowed = required | {"task", "cwd", "models_used", "output_truncated", "output_file", "detail",
                         "warnings", "files_changed", "usage", "session_id", "meta", "waited_seconds", "allowed"}
    return {k: v for k, v in result.items() if k in allowed and (k in required or k == "allowed" or v not in (None, "", [], {}))}


def _pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name != "nt":
            os.kill(pid, 0)
            return True
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            # Access denied means another user's live process.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def _normal_path(path):
    return os.path.normcase(os.path.realpath(path))


def _overlapping_paths(first, second):
    try:
        return os.path.commonpath([first, second]) in (first, second)
    except ValueError:
        return False


def _report_state_write(exc, label):
    if not getattr(exc, "_bridge_reported", False):
        print(f"state write failed: {label}: {exc}", file=sys.stderr)
        exc._bridge_reported = True


def _atomic_json(path, payload):
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(_json_dumps(payload), encoding="utf-8")
        _permission_retry(lambda: os.replace(temporary, path))
    except Exception as exc:
        _report_state_write(exc, path.name)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def _try_writer_lock(prepared):
    directory = _data_dir() / "locks"
    path = _normal_path(prepared["cwd"])
    lock = directory / (hashlib.sha1(path.encode("utf-8")).hexdigest()[:16] + ".json")
    # Serialize scan-and-create as well: different ancestor paths have different hashes.
    gate = directory / ".acquire"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with _file_lock(gate, time.monotonic() + 10, "writers"):
            for entry in directory.glob("*.json"):
                try:
                    record = json.loads(entry.read_text(encoding="utf-8"))
                    if not _pid_alive(record.get("pid")) or time.time() - record.get("started", 0) > 21600:
                        entry.unlink(missing_ok=True)
                        continue
                    if _overlapping_paths(path, record["path"]):
                        return None, record
                except (OSError, ValueError, KeyError, TypeError):
                    # An interrupted old write must not leave a permanent lock.
                    try:
                        if time.time() - entry.stat().st_mtime > 30:
                            entry.unlink(missing_ok=True)
                    except OSError:
                        pass
            record = {"path": path, "id": prepared["id"], "agent": prepared["agent"],
                      "pid": os.getpid(), "started": time.time()}
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return None, record
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False)
            return lock, None
    except TimeoutError:
        return None, {"agent": "another", "id": "unknown", "path": path, "started": time.time()}
    except OSError as exc:
        return None, {"ok": False, "error": "LOCK_UNAVAILABLE", "detail": str(exc)}


async def _acquire_writer(prepared, wait):
    started = time.monotonic()
    while True:
        lock, owner = _try_writer_lock(prepared)
        if lock:
            return lock, None
        if owner.get("error"):
            return None, owner
        if not wait or time.monotonic() - started >= prepared["params"]["timeout_seconds"]:
            age = max(0, int(time.time() - owner["started"]))
            return None, {"ok": False, "error": "CWD_BUSY",
                          "detail": f"{owner['agent']} run {owner['id']} has been writing in {owner['path']} for {age} s"}
        await asyncio.sleep(min(1, max(0.01, prepared["params"]["timeout_seconds"] - (time.monotonic() - started))))


SCAN_SKIPS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
              ".pytest_cache", ".idea", ".vs", "Library", "Temp", "obj", "dist", "build",
              ".serena"}  # serena's cache; an overlapping agy run may still hold it, the last run removes it


def _snapshot_tree_sync(cwd):
    files = {}
    try:
        data_dir = _data_dir().resolve()
        # A workspace inside the data folder (a dispatch worktree) holds the worker's files, not bookkeeping.
        if data_dir in Path(cwd).resolve().parents:
            data_dir = None
    except Exception:
        data_dir = None

    def in_data_dir(path):
        # The bridge's own bookkeeping must not show up as the worker's changes.
        try:
            resolved = Path(path).resolve()
            return data_dir is not None and (resolved == data_dir or data_dir in resolved.parents)
        except Exception:
            return False
    try:
        def git(*args):
            result = subprocess.run(["git", "-C", cwd, *args], capture_output=True, timeout=10,
                                    creationflags=subprocess_create_no_window())
            return result.returncode, result.stdout.decode("utf-8", errors="replace")
        code, inside = git("rev-parse", "--is-inside-work-tree")
        if code == 0 and inside.strip() == "true":
            code, status = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
            if code == 0:
                entries = status.split("\x00")
                index = 0
                while index < len(entries):
                    entry = entries[index]
                    index += 1
                    if len(entry) < 4:
                        continue
                    state, relative = entry[:2], entry[3:]
                    paths = [relative]
                    if "R" in state or "C" in state:
                        if index < len(entries) and entries[index]:
                            paths.append(entries[index])
                            index += 1
                    for relative in paths:
                        if in_data_dir(Path(cwd) / relative) or ".serena" in Path(relative).parts:
                            continue
                        try:
                            st = (Path(cwd) / relative).stat()
                            files[relative] = (state, st.st_mtime_ns, st.st_size)
                        except OSError:
                            files[relative] = (state, None, None)
                code, head = git("rev-parse", "HEAD")
                return {"method": "git", "files": files, "head": head.strip() if code == 0 else ""}
    except Exception:
        pass
    try:
        pending = [Path(cwd)]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name not in SCAN_SKIPS and not in_data_dir(entry.path):
                                pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                            stat = entry.stat(follow_symlinks=False)
                            files[Path(entry.path).relative_to(cwd).as_posix()] = (stat.st_mtime_ns, stat.st_size)
                            if len(files) > 20000:
                                return {"method": "skipped", "files": {}}
                    except OSError:
                        continue
        return {"method": "scan", "files": files}
    except Exception:
        return {"method": "skipped", "files": {}}


async def _snapshot_tree(cwd):
    try:
        return await asyncio.to_thread(_snapshot_tree_sync, cwd)
    except Exception:
        return {"method": "skipped", "files": {}}


def _diff_snapshots(before, after):
    first, second = before.get("files", {}), after.get("files", {})
    skipped = "skipped" in (before.get("method"), after.get("method"))
    def disk_value(snapshot, value):
        # Staging a dirty file changes porcelain flags without changing its bytes.
        return value[1:] if snapshot.get("method") == "git" and value is not None else value
    changed = [] if skipped else sorted(path for path in first.keys() | second.keys()
                                       if disk_value(before, first.get(path)) != disk_value(after, second.get(path)))
    result = {"method": "skipped" if skipped else after.get("method", "scan"), "count": len(changed), "files": changed[:30]}
    if len(changed) > 30:
        result["more"] = len(changed) - 30
    if before.get("method") == after.get("method") == "git" and before.get("head") != after.get("head"):
        result["commits"] = True
    return result


def _agent_slot(agent):
    caps = _load_config().get("max_parallel", {"claude": 1, "codex": 2, "antigravity": 2})
    cap = max(1, int(caps.get(agent, {"claude": 1, "codex": 2, "antigravity": 2}.get(agent, 1))))
    return _loop_primitive(f"slot:{agent}:{cap}", lambda: asyncio.Semaphore(cap))


async def _execute(prepared, *, job=False, wait_for_lock=False):
    started_wait = time.monotonic()
    slot = _agent_slot(prepared["agent"])
    await slot.acquire()
    lock = None
    try:
        write = _write_capable(prepared["agent"], prepared["mode"])
        if write:
            lock, busy = await _acquire_writer(prepared, wait_for_lock)
            if busy:
                waited = time.monotonic() - started_wait
                if waited >= 0.5:
                    prepared["waited_seconds"] = round(waited, 3)
                return busy
        waited = time.monotonic() - started_wait
        if waited >= 0.5:
            prepared["waited_seconds"] = round(waited, 3)
        snapshot = write or prepared["agent"] == "antigravity"
        before = await _snapshot_tree(prepared["cwd"]) if snapshot else None
        result = await _invoke_worker(prepared)
        did_start = result.get("_started", result.get("ok") or result.get("error") in {
            "TIMEOUT", "WORKER_ERROR", "QUOTA_EXHAUSTED", "AUTH_REQUIRED", "BUDGET_EXHAUSTED", "MAX_TURNS", "EMPTY_OUTPUT_TOKEN_LIMIT"})
        if snapshot and did_start:
            after = await _snapshot_tree(prepared["cwd"])
            changes = _diff_snapshots(before, after)
            result["files_changed"] = changes
            warnings = result.setdefault("warnings", [])
            if not write and changes["count"]:
                listed = ", ".join(changes["files"][:5])
                more = changes["count"] - min(5, len(changes["files"]))
                warnings.append(f"UNEXPECTED_FILE_CHANGES: a read-only run changed files: {listed}"
                                f"{f' (+{more} more)' if more > 0 else ''}. Another session or editor may "
                                "have changed them, check before blaming the worker.")
            if write and not changes["count"] and not changes.get("commits"):
                warnings.append("NO_FILE_CHANGES: a write-capable run changed nothing on disk")
            if changes.get("commits"):
                warnings.append("worker created commits")
            if result.get("error") == "TIMEOUT" and changes["count"]:
                warnings.append("TIMEOUT: the worker left partial edits; see files_changed")
        return result
    finally:
        try:
            if lock:
                if prepared.get("plan_id") and not prepared.get("worktree"):
                    prepared["_writer_lock"] = lock
                else:
                    lock.unlink(missing_ok=True)
        finally:
            slot.release()


_CLEANED_DATA = False


def _cleanup_data():
    global _CLEANED_DATA
    if _CLEANED_DATA:
        return
    _CLEANED_DATA = True
    try:
        root = _data_dir()
        jobstore.cleanup(root, 7)
        for name, days in (("outputs", 14), ("jobs", 7)):
            for path in (root / name).glob("*"):
                try:
                    if not path.is_file() or time.time() - path.stat().st_mtime <= days * 86400:
                        continue
                    # The job store already handles readable records, including live ones.
                    if name == "jobs" and path.suffix == ".json" and _find_job(path.stem) is not None:
                        continue
                    path.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def _cap_output(result):
    _cleanup_data()
    text = result.get("output", "")
    try:
        budget = max(1, int(_load_config().get("max_output_chars", 16000)))
        if len(text) > budget:
            path = _data_dir() / "outputs" / f"{result['id']}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            first = int(budget * 0.75)
            last = budget - first
            omitted = len(text) - budget
            result["output"] = text[:first] + f"\n[... {omitted} characters omitted; full text: {path} ...]\n" + text[-last:]
            result.update(output_truncated=True, output_file=str(path))
    except Exception:
        # Even an unwritable data directory must not return unbounded content.
        if len(text) > 16000:
            result["output"] = text[:12000] + "\n[... output omitted ...]\n" + text[-4000:]
            result["output_truncated"] = True


async def _invoke_worker(prepared):
    p = prepared["params"]
    agent = prepared["agent"]
    common = dict(prompt=prepared["prompt"], cwd=prepared["cwd"], model=prepared["model"],
                  timeout_seconds=p["timeout_seconds"])
    if "output_paths" in prepared:
        common["output_paths"] = prepared["output_paths"]
    if agent == "codex":
        return await _run_codex(**common, sandbox=prepared["mode"], reasoning_effort=p["effort"],
                                approve_for_me=p["approve_for_me"], mcp_servers=p["mcp_servers"], team=prepared["team"],
                                team_worker=prepared.get("team_worker", ""),
                                **({"block_network": True} if prepared.get("codex_no_network") else {}))
    if agent == "claude":
        return await _run_claude(**common, permission_mode=prepared["mode"], effort=p["effort"],
                                 resume_session_id=p["resume_session_id"], max_budget_usd=p["max_budget_usd"],
                                 allowed_commands=p["allowed_commands"], session_id=prepared.get("session_id", ""))
    if agent == "antigravity":
        common["model"] = prepared.get("selected_model", prepared["model"])
        return await _run_antigravity(**common, mode=prepared["mode"], effort=p["effort"],
                                      resume_session_id=p["resume_session_id"], team=prepared["team"],
                                      team_worker=prepared.get("team_worker", ""))
    raise ValueError(f"Unknown worker: {agent}")


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _append_log(entry):
    try:
        with _disk_guard("log"):
            path = _data_dir() / "delegations.jsonl"
            if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
                _permission_retry(lambda: os.replace(path, path.with_name("delegations.1.jsonl")))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(_json_dumps(entry) + "\n")
    except Exception as exc:
        _report_state_write(exc, "log")


def _log_delegation(prepared, result, job, output_chars):
    try:
        prompt = prepared.get("prompt", "")
        entry = {"t": _utc_now(), **{key: result.get(key) for key in
                 ("id", "agent", "model", "models_used", "mode", "cwd", "ok", "error",
                  "duration_seconds", "waited_seconds", "usage")}}
        entry.update(empty=not bool(result.get("output", "").strip()), prompt_chars=len(prompt),
                     prompt_sha=hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12],
                     output_chars=output_chars, files_changed=(result.get("files_changed") or {}).get("count"),
                     warnings=len(result.get("warnings", [])), job=job)
        _append_log(entry)
    except Exception:
        pass


def _finish(prepared, raw, started, job):
    result = _finalize(prepared, raw, started)
    _update_cooldown(prepared, {**result, "_cooldown_text": raw.get("_cooldown_text", "")})
    _log_delegation(prepared, result, job, len(str(raw.get("output") or "")))
    if not prepared.get("error") and (not prepared.get("plan_id") or not result["ok"]):
        _schedule_budget_refresh(prepared.get("agent"))
    return result


async def _delegate(agent, prompt, params: dict, *, delegation_id=None, job=False, wait_for_lock=False):
    started = time.monotonic()
    prepared = {"id": delegation_id or uuid.uuid4().hex[:10], "agent": str(agent or ""),
                "model": "", "mode": "", "prompt": str(prompt or ""), "warnings": []}
    try:
        if isinstance(params, _PreparedCall):
            prepared = params
        else:
            await _load_agy_models(agent, params)
            prepared = _prepare(agent, prompt, params, delegation_id=prepared["id"])
        result = prepared if "error" in prepared else await _execute(prepared, job=job, wait_for_lock=wait_for_lock)
    except Exception as exc:
        result = {"ok": False, "error": "INTERNAL_ERROR", "detail": f"{type(exc).__name__}: {exc}"}
    return _finish(prepared, result, started, job)


async def _dispatch_task(task, default_timeout=300):
    if not isinstance(task, dict):
        prepared = {"id": uuid.uuid4().hex[:10], "agent": "", "model": "", "mode": "", "prompt": ""}
        result = _finish(prepared, {"ok": False, "error": "INVALID_TASK"}, time.monotonic(), False)
        result["task"] = f"task-{uuid.uuid4().hex[:6]}"
        return result
    params = dict(task)
    if params.get("timeout_seconds") in (None, ""):
        params["timeout_seconds"] = default_timeout
    result = await _delegate(task.get("agent", ""), task.get("prompt", ""), params, wait_for_lock=True)
    result["task"] = str(task.get("id") or f"task-{uuid.uuid4().hex[:6]}")
    return result


def _read_logs():
    entries = []
    for filename in ("delegations.1.jsonl", "delegations.jsonl"):
        try:
            with (_data_dir() / filename).open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict):
                            entries.append(value)
                    except ValueError:
                        pass
        except OSError:
            pass
    return entries


def _archive_delegation_logs():
    root = _data_dir()
    archive = root / "archive"
    marker = archive / ".moved-0.5"
    with _disk_guard("log"):
        if marker.exists():
            return
        archive.mkdir(exist_ok=True)
        for path in root.glob("delegations*.jsonl"):
            suffix = path.name.removeprefix("delegations")
            target = archive / f"delegations-pre-0.5{suffix}"
            if target.exists():
                target = archive / f"{target.stem}-{uuid.uuid4().hex}{target.suffix}"
            _permission_retry(lambda: os.replace(path, target))
        marker.touch()


def _failed_checks_warnings():
    outcomes = {}
    for entry in _read_logs():
        if entry.get("type") == "outcome":
            fields = outcomes.setdefault(entry.get("id"), {})
            fields.update({key: entry[key] for key in ("checks_passed", "infra_error") if key in entry})
    recent = {}
    jobs = sorted(jobstore.list_jobs(_data_dir()), key=lambda job: job.get("finished_at") or 0, reverse=True)
    for job in jobs:
        if not job.get("plan_id") or job.get("status") not in {"done", "failed"}:
            continue
        if jobstore.successor_id(job):
            continue  # a later fix round or continuation carries this job's result
        outcome = outcomes.get(job["job_id"], {})
        if outcome.get("infra_error") or job.get("infra_error"):
            continue
        passed = outcome.get("checks_passed", (job.get("checks") or {}).get("passed"))
        if isinstance(passed, bool):
            recent.setdefault(job["agent"], []).append(passed)
    return [f"{agent}: {results[:5].count(False)} of the last 5 dispatched jobs failed their checks"
            for agent, results in sorted(recent.items()) if results[:5].count(False) >= 4]


REFUSAL_ERRORS = {
    "EMPTY_PROMPT", "PROMPT_FILE_INVALID", "UNKNOWN_AGENT", "INVALID_TASK", "RECURSION_LIMIT_REACHED",
    "INVALID_CWD", "CWD_REQUIRED", "CWD_NOT_ALLOWED", "CWD_BUSY", "INVALID_MODE", "MODE_NOT_ALLOWED",
    "WORKER_PROFILE_MISSING", "BINARY_NOT_FOUND",
    "SPAWN_FAILED", "COOLDOWN", "INVALID_ARGUMENT", "LOCK_UNAVAILABLE", "INVALID_MODEL",
}


def _stats(days):
    days = max(0, int(days))
    cutoff = time.time() - days * 86400
    entries = []
    for value in _read_logs():
        try:
            if datetime.fromisoformat(value["t"].replace("Z", "+00:00")).timestamp() >= cutoff:
                entries.append(value)
        except (ValueError, KeyError, TypeError):
            pass
    agents, ids, durations, models, costs = {}, {}, {}, {}, set()
    for entry in entries:
        if "agent" not in entry or "ok" not in entry:
            continue
        name = entry["agent"]
        if name not in agents:
            agents[name] = {"runs": 0, "ok": 0, "ok_rate": 0.0, "empty": 0, "refused": 0,
                            "median_seconds": 0.0, "errors": {}, "outcomes": {"accepted": 0, "fixed": 0, "rejected": 0},
                            "models": {}}
            durations[name], models[name] = [], {}
        stats = agents[name]
        ids[entry.get("id")] = name
        error = entry.get("error")
        if error in REFUSAL_ERRORS:
            stats["refused"] += 1
        else:
            stats["runs"] += 1
            stats["ok"] += bool(entry["ok"])
            stats["empty"] += bool(entry.get("empty"))
            durations[name].append(float(entry.get("duration_seconds") or 0))
            for model in entry.get("models_used") or [entry.get("model", "default")]:
                models[name][model] = models[name].get(model, 0) + 1
            usage = entry.get("usage") or {}
            if isinstance(usage.get("cost_usd"), (float, int)):
                stats["cost_usd"] = stats.get("cost_usd", 0) + usage["cost_usd"]
                costs.add(name)
        if error:
            stats["errors"][error] = stats["errors"].get(error, 0) + 1
            if entry.get("t", "") >= stats.get("last_failure", {}).get("t", ""):
                stats["last_failure"] = {"t": entry["t"], "error": error}
    for entry in entries:
        if entry.get("type") == "outcome" and entry.get("id") in ids and entry.get("verdict") in {"accepted", "fixed", "rejected"}:
            agents[ids[entry["id"]]]["outcomes"][entry["verdict"]] += 1
    for name, stats in agents.items():
        stats["ok_rate"] = round(stats["ok"] / stats["runs"], 4) if stats["runs"] else 0.0
        stats["median_seconds"] = round(statistics.median(durations[name]), 3) if durations[name] else 0.0
        stats["models"] = dict(sorted(models[name].items(), key=lambda item: (-item[1], item[0]))[:5])
        if name in costs:
            stats["cost_usd"] = round(stats["cost_usd"], 6)
    runs = sum(a["runs"] for a in agents.values())
    ok = sum(a["ok"] for a in agents.values())
    return {"days": days, "agents": agents, "totals": {"runs": runs, "ok_rate": round(ok / runs, 4) if runs else 0.0}}


@server.tool(structured_output=False)
async def record_outcome(delegation_id: str, verdict: str = "", note: str = "",
                         checks_passed: str = "", orchestrator_changed_files: int = -1,
                         infra_error: str = "") -> str:
    """Record a verdict (accepted, fixed, rejected) or objective outcome fields.
    checks_passed accepts "true" or "false". Use infra_error for infrastructure failures.
    """
    allowed = ["accepted", "fixed", "rejected"]
    if verdict and verdict not in allowed:
        return _json_dumps({"ok": False, "error": "INVALID_VERDICT", "allowed": allowed})
    check = checks_passed.strip().lower()
    if check not in {"", "true", "false"} or orchestrator_changed_files < -1:
        return _json_dumps({"ok": False, "error": "INVALID_ARGUMENT", "detail": "Invalid check result or file count"})
    fields = {}
    if check:
        fields["checks_passed"] = check == "true"
    if orchestrator_changed_files >= 0:
        fields["orchestrator_changed_files"] = orchestrator_changed_files
    if infra_error.strip():
        fields["infra_error"] = infra_error.strip()[:300]
    if not (verdict or note.strip() or fields):
        return _json_dumps({"ok": False, "error": "OUTCOME_REQUIRED",
                            "detail": "give at least one of: verdict (accepted, fixed, rejected), note, "
                                      "checks_passed, orchestrator_changed_files, infra_error"})
    known = _find_job(delegation_id) is not None or any(
        entry.get("id") == delegation_id and "agent" in entry for entry in _read_logs())
    _append_log({"t": _utc_now(), "type": "outcome", "id": delegation_id, "verdict": verdict,
                 "note": note[:300], **fields})
    return _json_dumps({"ok": True, "known_id": known})


@server.tool(structured_output=False)
async def bridge_stats(days: int = 14) -> str:
    """Summarize delegation counts, failures, durations, models, costs, and outcomes."""
    return _json_dumps(_stats(days))


@server.tool(structured_output=False)
async def set_cooldown(key: str, minutes: int = 0, reason: str = "") -> str:
    """Set a worker cooldown in minutes; zero clears it, or clears every key with 'all'."""
    try:
        with _disk_guard("cooldowns"):
            data = _load_cooldowns(for_write=True)
            if minutes > 0:
                now = time.time()
                data[key] = {"until": now + minutes * 60, "reason": reason, "detail": "", "set_at": now}
            elif key == "all":
                data.clear()
            else:
                data.pop(key, None)
            _atomic_json(_data_dir() / "cooldowns.json", data)
    except Exception as exc:
        _report_state_write(exc, "cooldowns")
        return _json_dumps({"ok": False, "error": "STATE_WRITE_FAILED", "detail": str(exc)})
    return _json_dumps(data)


def _notes_path():
    raw = _load_config().get("worker_notes_file") or "worker_notes.md"
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_DIR / path


WORKER_NOTE_SECTIONS = ("codex", "antigravity", "claude", "general")


def _read_notes():
    notes, agent, remaining = {}, None, 2000
    try:
        for line in _notes_path().read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                agent = line[3:].strip().lower()
                continue
            if agent not in WORKER_NOTE_SECTIONS:
                continue
            if re.match(r"^- \d{4}-\d{2}-\d{2} ", line) and len(notes.get(agent, [])) < 5 and remaining > 0:
                text = line[2:]
                if len(text) > remaining:
                    continue
                notes.setdefault(agent, []).append(text)
                remaining -= len(text)
    except (OSError, ValueError):
        pass
    return notes


@server.tool(structured_output=False)
async def add_worker_note(agent: str, note: str) -> str:
    """Add a dated note under codex, antigravity, claude, or general; newest first."""
    agent = agent.strip().lower()
    if agent not in WORKER_NOTE_SECTIONS:
        return _json_dumps({"ok": False, "error": "UNKNOWN_AGENT", "allowed": WORKER_NOTE_SECTIONS})
    path = _notes_path()
    with _disk_guard("notes"):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        heading = f"## {agent}"
        index = next((i for i, line in enumerate(lines) if line.strip().lower() == heading), None)
        if index is None:
            if lines and lines[-1]:
                lines.append("")
            lines.append(heading)
            index = len(lines) - 1
        note = note.strip()
        dated = re.match(r"\d{4}-\d{2}-\d{2} ", note)
        text = " ".join(note[:400].splitlines())
        lines.insert(index + 1, f"- {text}" if dated else f"- {datetime.now().date().isoformat()} {text}")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
            _permission_retry(lambda: os.replace(temporary, path))
        except Exception as exc:
            _report_state_write(exc, "notes")
            raise
        finally:
            temporary.unlink(missing_ok=True)
        stop = next((i for i in range(index + 2, len(lines)) if lines[i].startswith("## ")), len(lines))
        count = sum(line.startswith("- ") for line in lines[index + 1:stop])
    return _json_dumps({"ok": True, "agent": agent, "count": count})


@server.tool(structured_output=False)
async def bridge_status(verbose: bool = False) -> str:
    """Report worker availability, active cooldowns, recent stats, and notes; verbose adds config."""
    cfg = _load_config()
    config_error = _CONFIG_ERROR
    claude, codex, agy = _resolve_claude(), _resolve_codex_cmd(), _resolve_agy()
    profile = "separate" if _claude_profile_dir() else ("orchestrator" if cfg.get("claude_allow_orchestrator_account") else "missing")
    workers = {"claude": {"available": claude is not None, "profile": profile},
               "codex": {"available": codex is not None}, "antigravity": {"available": agy is not None}}
    if _same_claude_account():
        workers["claude"]["same_account"] = True
    cooldowns = {key: {"until": datetime.fromtimestamp(value["until"]).strftime("%Y-%m-%d %H:%M"),
                       "minutes_left": round((value["until"] - time.time()) / 60, 1),
                       "reason": value.get("reason", "")} for key, value in _load_cooldowns().items()}
    agy_models = await asyncio.to_thread(_agy_models) if agy else None
    result = {"version": BRIDGE_VERSION, "depth": CURRENT_DEPTH, "max_depth": MAX_DEPTH,
              "team": {agent: _team_models(agent, cfg, agy_models if agent == "antigravity" else None)
                       for agent in TEAM_DEFAULTS},
              "workers": workers, "cooldowns": cooldowns, "notes": _read_notes(),
              "playbook": "call bridge_playbook", "warnings": _failed_checks_warnings()}
    try:
        orphans = worktrees.sweep_worktrees_root(_data_dir() / "worktrees")
    except OSError:
        orphans = []
    if orphans:
        shown = ", ".join(str(p) for p in orphans[:5])
        more = f" and {len(orphans) - 5} more" if len(orphans) > 5 else ""
        result["warnings"] = [*result["warnings"],
            f"{len(orphans)} orphaned worktree folder(s) whose repository is gone: {shown}{more}. "
            "Delete those folders by hand."]
    stale = _stale_departments()
    report = _budget_report(agy_models=agy_models)
    summary = {"levels": {name: dep["level"] for name, dep in report["departments"].items()},
               "meaning": "spend/normal: use freely; save: lean lightly, short tasks and reviews still fine, "
                          "plan_dispatch prices each task; blocked: routing skips it"}
    if stale:
        _schedule_stale_refresh(stale)
    if _STALE_TASK is not None and not _STALE_TASK.done():
        summary["note"] = STALE_NOTE
    agy_dep = report["departments"].get("antigravity") or {}
    if agy_dep.get("groups"):
        summary["antigravity"] = {"groups": agy_dep["groups"], "pick": agy_dep["pick"]}
    result["budget"] = summary
    stats = _stats(7)["agents"]
    if any(value["runs"] for value in stats.values()):
        result["stats_7d"] = {agent: f"{value['runs']} runs, {value['ok']} ok, {value['empty']} empty"
                              for agent, value in stats.items()}
    if config_error:
        result["config_error"] = config_error
    if verbose:
        workers["claude"]["path"] = claude
        workers["claude"]["profile_dir"] = _claude_profile_dir()
        workers["codex"]["cmd"] = codex
        workers["antigravity"]["path"] = agy
        workers["antigravity"]["models"] = agy_models
        result.update(allowed_modes=cfg.get("allowed_modes", DEFAULT_ALLOWED_MODES),
                      max_parallel=cfg.get("max_parallel", {"claude": 1, "codex": 2, "antigravity": 2}),
                      data_dir=str(_data_dir()))
    return _json_dumps(result)


@server.tool(structured_output=False)
async def bridge_playbook() -> str:
    """Return the bridge playbook and its version line."""
    text = (PROJECT_DIR / "playbook.md").read_text(encoding="utf-8")
    return _json_dumps({"version": text.splitlines()[0], "text": text})


def _own_usage(text):
    path = _data_dir() / "own_usage.json"
    now = time.time()
    if text.strip():
        if budget.own_usage_windows(json.loads(text)) is None:
            raise ValueError("expected a JSON list")
        own = budget.parse_own_usage(text)
        if not own:
            raise ValueError("no usable entries (need label, percentUsed, resetsAt)")
        _atomic_json(path, {"text": text, "at": now})
        return own
    try:
        stored = json.loads(_read_state(path))
        if 0 <= now - float(stored["at"]) <= 600:
            return budget.parse_own_usage(stored["text"]) or None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


@server.tool(structured_output=False)
async def bridge_budget(own_usage: str = "", refresh: bool = False) -> str:
    """Read every department's 5-hour and weekly limits; say how hard each may be leaned on.
    own_usage: the orchestrator's own usage as JSON text (a list of label/percentUsed/resetsAt, or the whole get_usage output).
    refresh: ignore the cache. Levels: spend, normal, unknown, save, blocked; 'order' is best first."""
    try:
        own = _own_usage(own_usage) if own_usage.strip() else None
    except ValueError as exc:
        return _json_dumps({"ok": False, "error": "INVALID_ARGUMENT", "detail": f"own_usage: {exc}"})
    except OSError as exc:
        return _json_dumps({"ok": False, "error": "STATE_WRITE_FAILED", "detail": str(exc)})
    state_path, history_path = _budget_paths()
    state = await asyncio.to_thread(budget.refresh, _budget_readers(), state_path, history_path,
                                    time.time(), force=bool(refresh))
    state = {name: entry for name, entry in state.items() if name in BUDGET_DEPARTMENTS}
    if not _claude_profile_dir():
        state.pop("claude", None)
    agy_models = await asyncio.to_thread(_agy_models, bool(refresh))
    return _json_dumps(_budget_report(state, own, agy_models))


def _dispatch_manifest():
    manifest = capabilities.load_manifest(PROJECT_DIR / "departments.json")
    cfg = _load_config()
    for agent, department in manifest["departments"].items():
        allowed = cfg.get("allowed_modes", {}).get(agent, DEFAULT_ALLOWED_MODES[agent])
        department["modes"] = {mode: entry for mode, entry in department["modes"].items() if mode in allowed}
        department["max_parallel"] = max(1, int(cfg.get("max_parallel", {}).get(agent, department["max_parallel"])))
    return manifest


async def _refresh_dispatch_quota(agent, model=""):
    def refresh():
        readers = _budget_readers()
        state = budget.refresh(readers, *_budget_paths(), time.time(), force=True, only=[agent])
        snapshot = state.get(agent, {})
        if agent not in readers or not snapshot.get("ok") or snapshot.get("error"):
            return None
        view = dispatch.view_for_model(dispatch.quota_views(_budget_report(state=state)), agent, model)
        return dispatch._quota_left(view)
    return await asyncio.wait_for(asyncio.to_thread(refresh), timeout=30)


def _dispatch_deps(own=None):
    root = _data_dir()
    manifest = _dispatch_manifest()
    models = _AGY_MODELS["ids"]
    report = _budget_report(own=own, agy_models=models)
    cfg = _load_config()
    cooldowns = _load_cooldowns()
    configured = set(cfg.get("antigravity_models", []))
    cooling = set(cooldowns) & {"codex", "claude"}
    if configured and all(f"antigravity:{model}" in cooldowns for model in configured):
        cooling.add("antigravity")
    pick = (_antigravity_pick(report) or {}).get("single", "")
    if not pick or f"antigravity:{pick}" in cooldowns:
        pick = _antigravity_model("", models)
    for agent, default in (("codex", cfg.get("codex_default_model", "")), ("antigravity", pick)):
        lane_models = manifest["departments"][agent]["models"]
        lane_models.update({size: model or default for size, model in lane_models.items()})

    table = manifest["costs"]
    state_path = root / "costs.json"

    def observe(*args):
        with _disk_guard("costs"):
            costs = CostModel.load(table, state_path)
            costs.observe(*args)
            costs.save(state_path)

    return dispatch.Deps(
        data_dir=root, manifest=manifest,
        verified=capabilities.load_verified(root / "capabilities_verified.json"),
        costs=CostModel.load(table, state_path), budget_report=lambda _: report, own_usage=lambda _: own,
        running=lambda: jobstore.running_counts(root), cooldowns=lambda: frozenset(cooling),
        start_job=_start_dispatch_job, refresh_quota=_refresh_dispatch_quota,
        fix_round=_dispatch_fix_round, now=time.time, observe_cost=observe,
        auto_continue=cfg.get("auto_continue", "auto"), cancel_job=_cancel_dispatch_job,
    )


@server.tool(structured_output=False)
async def plan_dispatch(tasks: list[dict], urgent: bool = False, orchestrator: str = "claude-code",
                        own_usage: str = "") -> str:
    """Validate task briefs and plan lanes, costs and worktrees. Plans expire after 3 hours.
    own_usage is the orchestrator's current usage as JSON text, as in bridge_budget.
    """
    try:
        own = _own_usage(own_usage)
    except ValueError as exc:
        return _json_dumps({"ok": False, "error": "INVALID_ARGUMENT", "detail": f"own_usage: {exc}"})
    except OSError as exc:
        return _json_dumps({"ok": False, "error": "STATE_WRITE_FAILED", "detail": str(exc)})
    try:
        await _refresh_stale_budget()
        result = await dispatch.plan_dispatch(tasks, _dispatch_deps(own), orchestrator=orchestrator, urgent=urgent)
        if result["ok"]:
            result["warnings"].extend(_failed_checks_warnings())
    except OSError as exc:
        return _json_dumps({"ok": False, "error": "DISPATCH_STATE_ERROR", "detail": str(exc)})
    return _json_dumps(result)


@server.tool(structured_output=False)
async def run_dispatch(plan_id: str, overrides: str = "", own_usage: str = "") -> str:
    """Re-route a saved plan and start its bridge jobs. Returns self briefs and a wait command.
    overrides is JSON text mapping task IDs to "skip" or {"pin": "department"}.
    """
    if depth := _check_depth():
        return _json_dumps({"ok": False, **depth})
    try:
        pins = json.loads(overrides) if overrides.strip() else {}
        if not isinstance(pins, dict):
            raise ValueError("expected a JSON object keyed by task ID")
    except ValueError as exc:
        return _json_dumps({"ok": False, "error": "INVALID_OVERRIDES", "detail": str(exc)})
    try:
        own = _own_usage(own_usage)
    except ValueError as exc:
        return _json_dumps({"ok": False, "error": "INVALID_ARGUMENT", "detail": f"own_usage: {exc}"})
    except OSError as exc:
        return _json_dumps({"ok": False, "error": "STATE_WRITE_FAILED", "detail": str(exc)})
    try:
        await _refresh_stale_budget()
        return _json_dumps(await dispatch.run_dispatch(plan_id, _dispatch_deps(own), overrides=pins))
    except OSError as exc:
        return _json_dumps({"ok": False, "error": "DISPATCH_STATE_ERROR", "detail": str(exc)})


@server.tool(structured_output=False)
async def continue_job(job_id: str, to: str = "auto", note: str = "", from_review: str = "") -> str:
    """Continue a finished dispatch job in its original workspace.
    Pass a department name to pin it, or use auto to route by capability and quota; auto stays with the job's own department when it can.
    A pin carries over to automatic continuations of that job: they never switch department.
    from_review: job id of a finished jury summary or of any juror; either way the writer gets every member's report, and the summary if there is one.
    """
    if depth := _check_depth():
        return _json_dumps({"ok": False, **depth})
    try:
        result = await dispatch.continue_job(job_id, _dispatch_deps(_own_usage("")), to=to, note=note,
                                              from_review=from_review)
    except OSError as exc:
        result = {"ok": False, "error": "DISPATCH_STATE_ERROR", "detail": str(exc)}
    return _json_dumps(result)


async def _probe_capability(agent, mode, cap):
    with tempfile.TemporaryDirectory(prefix="agent-bridge-probe-") as temp:
        cwd = Path(temp)
        token = uuid.uuid4().hex
        artifact = cwd / "probe.txt"
        if cap == "read":
            (cwd / "token.txt").write_text(token, encoding="utf-8")
        prompts = {
            "read": "Read token.txt in the working directory. Report the token from the file.",
            "edit": f"Create probe.txt in the working directory with just this token: {token}",
            "shell": 'Run python -c "print(40+2)" using your shell tool. Report the observed output.',
            "tests": (f"Write probe_test.py with one unittest that prints {token} and passes. "
                      "Run python -m unittest probe_test and report the full test output."),
            "web": "Open https://example.com with your web tool and report its HTML <title> text.",
        }
        result = await asyncio.wait_for(_delegate(agent, prompts[cap], {
            "mode": mode, "cwd": str(cwd), "timeout_seconds": 180,
        }), timeout=180)
        if not result["ok"]:
            return False, result.get("error") or "PROBE_FAILED"
        output = result.get("output", "")
        if cap == "edit":
            passed = artifact.is_file() and artifact.read_text(encoding="utf-8").strip() == token
        elif cap == "read":
            passed = token in output
        elif cap == "shell":
            passed = bool(re.search(r"(?<!\w)42(?!\w)", output))
        elif cap == "tests":
            test = cwd / "probe_test.py"
            passed = (test.is_file() and token in test.read_text(encoding="utf-8") and token in output
                      and "Ran 1 test" in output and bool(re.search(r"(?m)^OK\s*$", output)))
        else:
            passed = "Example Domain" in output
        return passed, None if passed else "PROBE_EVIDENCE_MISSING"


@server.tool(structured_output=False)
async def bridge_probe(department: str = "", caps: str = "") -> str:
    """Probe worker capabilities by mode in temporary folders, with a 180-second limit per run.
    Omit department for all. caps is a comma-separated list of read, edit, shell, tests, web.
    """
    if depth := _check_depth():
        return _json_dumps({"ok": False, **depth})
    departments = _dispatch_manifest()["departments"]
    department = department.strip().lower()
    if department and department not in departments:
        return _json_dumps({"ok": False, "error": "UNKNOWN_DEPARTMENT"})
    supported = capabilities.CAPS - capabilities.POLICY_CAPS
    requested = set(re.split(r"[,\s]+", caps.strip().lower())) if caps.strip() else supported
    if requested - supported:
        return _json_dumps({"ok": False, "error": "INVALID_CAPS", "caps": sorted(requested - supported)})
    path = _data_dir() / "capabilities_verified.json"

    async def probe_department(agent, modes):
        results = []
        for mode, info in modes.items():
            for cap in sorted(requested.intersection(info["caps"])):
                try:
                    ok, error = await _probe_capability(agent, mode, cap)
                except TimeoutError:
                    ok, error = False, "TIMEOUT"
                except Exception as exc:
                    ok, error = False, f"{type(exc).__name__}: {exc}"
                at = _utc_now()
                # An unavailable worker says nothing about the capability: keep the earlier verdict.
                infra = not ok and (error in REFUSAL_ERRORS or ": " in str(error)
                                    or error in ("TIMEOUT", "QUOTA_EXHAUSTED", "EMPTY_OUTPUT"))
                if not infra:
                    try:
                        with _disk_guard("capabilities"):
                            capabilities.save_verified(path, agent, mode, cap, ok, at)
                    except OSError as exc:
                        ok, error = False, f"STATE_WRITE_FAILED: {exc}"
                results.append({"department": agent, "mode": mode, "cap": cap,
                                "ok": ok, "error": error, "at": at, "saved": not infra})
        return results

    groups = await asyncio.gather(*(probe_department(agent, info["modes"])
                                    for agent, info in departments.items() if not department or agent == department))
    results = [row for group in groups for row in group]
    return _json_dumps({"ok": bool(results) and all(row["ok"] for row in results), "results": results})


@server.tool(structured_output=False)
async def delegate_codex(
    prompt: str,
    cwd: str = "",
    model: str = "",
    sandbox: str = "read-only",
    reasoning_effort: str = "",
    approve_for_me: bool = False,
    timeout_seconds: int = 300,
    mcp_servers: str = "",
    prompt_file: str = "",
    team: bool = False,
) -> str:
    """Run a Codex CLI task; sandbox is read-only (default) or workspace-write.
    team enables built-in sub-agents. MCP servers are off unless named in mcp_servers.
    reasoning_effort defaults to medium; prompt_file appends UTF-8 file text.
    """
    res = await _delegate("codex", prompt, dict(
        cwd=cwd, model=model, mode=sandbox, effort=reasoning_effort,
        approve_for_me=approve_for_me, timeout_seconds=timeout_seconds,
        mcp_servers=mcp_servers, prompt_file=prompt_file, team=team))
    return _json_dumps(res)


@server.tool(structured_output=False)
async def delegate_claude(
    prompt: str,
    cwd: str = "",
    model: str = "",
    permission_mode: str = "read",
    effort: str = "",
    timeout_seconds: int = 300,
    resume_session_id: str = "",
    max_budget_usd: float = 0,
    allowed_commands: str = "",
    prompt_file: str = "",
) -> str:
    """Run a task on the Claude worker account (claude -p). permission_mode: 'read' (default: read files and run
    read-only shell commands), 'edit' (also edit files; no other commands), 'auto' (edit and run commands that
    pass Claude Code's safety classifier). model: '' (worker default), 'haiku', 'sonnet', 'opus'.
    allowed_commands: comma-separated command prefixes the worker may run, e.g. 'dotnet test,git diff'.
    resume_session_id continues an earlier worker session; prompt_file reads the prompt from a file."""
    res = await _delegate("claude", prompt, dict(
        cwd=cwd, model=model, mode=permission_mode, effort=effort,
        timeout_seconds=timeout_seconds, resume_session_id=resume_session_id,
        max_budget_usd=max_budget_usd, allowed_commands=allowed_commands, prompt_file=prompt_file))
    return _json_dumps(res)


@server.tool(structured_output=False)
async def delegate_antigravity(
    prompt: str,
    cwd: str = "",
    model: str = "",
    mode: str = "plan",
    effort: str = "",
    timeout_seconds: int = 300,
    resume_session_id: str = "",
    prompt_file: str = "",
    team: bool = False,
) -> str:
    """Run an Antigravity task: plan (default) or accept-edits; auto requires config permission.
    team enables built-in sub-agents and selects the team head unless model overrides it.
    resume_session_id continues a conversation; prompt_file appends UTF-8 file text.
    """
    res = await _delegate("antigravity", prompt, dict(
        cwd=cwd, model=model, mode=mode, effort=effort, timeout_seconds=timeout_seconds,
        resume_session_id=resume_session_id, prompt_file=prompt_file, team=team))
    return _json_dumps(res)


@server.tool(structured_output=False)
async def run_parallel_agents(
    tasks: list[dict[str, Any]],
    max_concurrency: int = 4,
    timeout_seconds: int = 360,
) -> str:
    """Run heterogeneous tasks concurrently; each task needs agent and prompt.
    Modes: codex read-only/workspace-write; claude read/edit/auto/manual/dontAsk;
    antigravity plan/accept-edits.
    Codex and Antigravity tasks accept team=true for built-in sub-agents.
    """
    if not tasks:
        return _json_dumps({"count": 0, "results": []})

    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    async def _bounded(item: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            return await _dispatch_task(item, default_timeout=timeout_seconds)

    started = time.monotonic()
    results = await asyncio.gather(*(_bounded(t) for t in tasks), return_exceptions=True)
    for i, result in enumerate(results):
        if isinstance(result, BaseException):
            task = tasks[i] if isinstance(tasks[i], dict) else {}
            result = _finish({"id": uuid.uuid4().hex[:10], "agent": str(task.get("agent", "")),
                                "model": str(task.get("model", "")), "mode": str(task.get("mode", "")),
                                "prompt": str(task.get("prompt") or "")},
                               {"ok": False, "error": "INTERNAL_ERROR", "detail": f"{type(result).__name__}: {result}"},
                               time.monotonic(), False)
            result["task"] = str(task.get("id") or f"task-{uuid.uuid4().hex[:6]}")
            results[i] = result
    return _json_dumps(
        {
            "count": len(results),
            "wall_seconds": round(time.monotonic() - started, 3),
            "results": list(results),
        },
    )


def _save_job(job, brief=""):
    try:
        return jobstore.create_job(_data_dir(), job, brief)
    except OSError as exc:
        _report_state_write(exc, "job")
        return None


def _compact_job_result(result):
    return {"ok": result["ok"], "error": result.get("error"),
            "output_chars": len(result.get("output", ""))}


def _finish_job(job_id, result, status=None, fields=None):
    job = _JOBS[job_id]
    if job["status"] != "running":
        return
    changes = {**(fields or {}), "status": status or ("done" if result["ok"] else "failed"),
               "finished_at": time.time(),
               "result_summary": {**_compact_job_result(result),
                                  "files_changed": (result.get("files_changed") or {}).get("count", 0)}}
    job.update(changes, result=result)
    try:
        data_dir = _data_dir()
        jobstore.write_result(data_dir, job_id, result)
        jobstore.update_job(data_dir, job_id, changes)
    except OSError as exc:
        _report_state_write(exc, "job")


def _cancelled_job_result(prepared, started):
    return _finish(prepared, {"ok": False, "error": "CANCELLED"}, started, True)


_JOB_SPEC_KEYS = ("agent", "mode", "model", "effort", "team", "cwd", "prompt", "timeout_seconds",
                  "plan_id", "task_id", "member", "branch", "worktree", "base", "dirty",
                  "done", "owned_paths", "quota_before", "fix_round", "resume_session_id",
                  "needs", "size", "orchestrator", "urgent", "original_brief_job_id", "review_fixes", "pinned_department")


async def _start_dispatch_job(spec):
    started = time.monotonic()
    agent, prompt = spec["agent"], spec["prompt"]
    params = {key: value for key, value in spec.items() if key in TASK_KEYS}
    await _load_agy_models(agent, params)
    # The plan already added private_data where needed; continue_job checks its own note.
    prepared = _prepare(agent, prompt, params, guard=False)
    if "error" in prepared:
        result = _finish(prepared, prepared, started, True)
    else:
        prepared.update(plan_id=spec["plan_id"], worktree=spec["worktree"])
        if agent == "codex" and prepared["mode"] == "workspace-write" and "web" not in (spec.get("needs") or ()):
            prepared["codex_no_network"] = True
        chosen = prepared.get("selected_model") or ""
        if chosen and chosen != spec.get("model") and spec.get("quota_before") is not None:
            # The model is picked here, not at routing: read the quota group that model draws on.
            left, error = await asyncio.to_thread(_group_quota_left, agent, chosen)
            spec = {**spec, "quota_before": left or spec["quota_before"]}
            if error:
                spec["quota_before_note"] = f"QUOTA_BEFORE_UNREAD: {error}; kept the routing-time reading"
        result = _start_job(prepared, started, spec)
    if not result.get("job_id"):
        raise RuntimeError(f"{result['error']}: {result.get('detail', '')}".rstrip(": "))
    return result["job_id"]


def _group_quota_left(agent, model):
    """quota_before for a job on this model, and an error: its quota group's buckets when the department has groups."""
    try:
        key = _dispatch_manifest()["departments"].get(agent, {}).get("quota_key", agent)
        views = dispatch.quota_views(_budget_report())
        return dispatch._quota_left(dispatch.view_for_model(views, key, model)), ""
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


async def _dispatch_fix_round(record, tail):
    spec = {key: record[key] for key in _JOB_SPEC_KEYS if key in record}
    spec["prompt"] += f'\n\n## Previous attempt failed\n`{record["done"]}` output:\n{tail}'
    spec["fix_round"] = 1
    spec.pop("resume_session_id", None)
    if record["agent"] in {"claude", "antigravity"}:
        spec["resume_session_id"] = record["result"].get("session_id", "")
    view = dispatch.view_for_model(dispatch.quota_views(_budget_report()), record["agent"], record.get("model", ""))
    spec["quota_before"] = dispatch._quota_left(view)
    return await _start_dispatch_job(spec)


@server.tool(structured_output=False)
async def start_agent_job(
    agent: str, prompt: str, cwd: str = "", model: str = "", mode: str = "",
    sandbox: str = "read-only", effort: str = "", timeout_seconds: int = 600,
    resume_session_id: str = "", prompt_file: str = "", team: bool = False,
) -> str:
    """Start a validated background task; poll check_agent_job or cancel_agent_job.
    Modes: codex read-only/workspace-write; claude read/edit/auto/manual/dontAsk;
    antigravity plan/accept-edits.
    """
    params = dict(cwd=cwd, model=model, mode=mode, effort=effort, timeout_seconds=timeout_seconds,
                  resume_session_id=resume_session_id, prompt_file=prompt_file, team=team)
    if agent.strip().lower() == "codex" and not mode:
        params["sandbox"] = sandbox
    started = time.monotonic()
    job_id = uuid.uuid4().hex[:10]
    try:
        await _load_agy_models(agent, params)
        prepared = _prepare(agent, prompt, params, delegation_id=job_id)
    except Exception as exc:
        prepared = {"id": job_id, "agent": agent, "model": model, "mode": mode, "prompt": prompt,
                    "ok": False, "error": "INTERNAL_ERROR", "detail": f"{type(exc).__name__}: {exc}"}
    if "error" in prepared:
        return _json_dumps(_finish(prepared, prepared, started, True))
    return _json_dumps(_start_job(prepared, started))


def _start_job(prepared, started, spec=None):
    job_id = prepared["id"]
    agent = prepared["agent"]
    prompt = prepared["prompt"]
    brief = prompt
    if spec is None and agent != "claude":
        brief = _worker_prompt(agent, prompt, prepared["team"], prepared.get("team_worker", ""), prepared["mode"])
    job = {**(spec or {}), "job_id": job_id, "agent": agent, "status": "running",
           "started_at": time.time(), "finished_at": None, "prompt_chars": len(prompt),
           "mode": prepared["mode"], "model": prepared.get("selected_model", prepared["model"]) or "default",
           "cwd": prepared["cwd"], **jobstore.owner_fields()}
    if _save_job(job, brief) is None:
        return _finish(prepared, {"ok": False, "error": "STATE_WRITE_FAILED",
                                  "detail": "Could not create the background job record."}, started, True)
    _JOBS[job_id] = job
    prepared["output_paths"] = jobstore.output_paths(_data_dir(), job_id)

    async def runner():
        status = None
        fields = None
        try:
            try:
                result = await _delegate(prepared["agent"], prepared["prompt"], prepared,
                                         delegation_id=job_id, job=True, wait_for_lock=True)
            except asyncio.CancelledError:
                result = _cancelled_job_result(prepared, started)
                status = "cancelled"
            except Exception as exc:
                result = _finish(prepared, {"ok": False, "error": "INTERNAL_ERROR",
                                           "detail": f"{type(exc).__name__}: {exc}"}, started, True)
            deps = None
            if job.get("plan_id"):
                job["_finalizing"] = True
                try:
                    deps = _dispatch_deps(_own_usage(""))
                    fields = await dispatch.after_job({**job, "result": result, "finished_at": time.time()}, deps)
                except Exception as exc:
                    result = {**result, "ok": False, "error": "DISPATCH_FINALIZE_FAILED",
                              "detail": f"{type(exc).__name__}: {exc}"}
            _finish_job(job_id, result, status, fields)
            if deps is not None:
                await _settle_jury_after(job, deps)
        finally:
            job.pop("_finalizing", None)
            lock = prepared.pop("_writer_lock", None)
            if lock:
                try:
                    lock.unlink(missing_ok=True)
                except OSError as exc:
                    _report_state_write(exc, "writer lock")
        return result
    def done(task):
        if task.cancelled() and _JOBS[job_id]["status"] == "running":
            _finish_job(job_id, _cancelled_job_result(prepared, started), "cancelled")
    task = asyncio.create_task(runner())
    task.add_done_callback(done)
    _JOB_TASKS[job_id] = task
    return {"job_id": job_id, "status": "running"}


async def _settle_jury_after(job, deps):
    """Jurors finishing together each saw the other running while they finalized; settle once terminal."""
    try:
        if dispatch.jury_unsettled(_data_dir(), job):
            await dispatch.settle_jury(job, deps)
    except Exception as exc:
        print(f"agent-bridge: jury settle failed for {job.get('job_id')}: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def _cancel_dispatch_job(job_id):
    """Cancel a running job of this bridge process (a jury summary made stale by a newer member report)."""
    job, task = _JOBS.get(job_id), _JOB_TASKS.get(job_id)
    if job and task and not task.done() and job.get("status") == "running" and not job.get("_finalizing"):
        task.cancel()


def _find_job(job_id):
    if job_id in _JOBS:
        return _JOBS[job_id]
    data_dir = _data_dir()
    try:
        record = jobstore.read_job(data_dir, job_id)
        if record is not None:
            return record
        folder = jobstore.job_dir(data_dir, job_id)
    except ValueError:
        return None
    # Preserve the read retry when a concurrent replacement temporarily locks a record.
    for path in (folder / "job.json", folder.with_suffix(".json")):
        try:
            record = json.loads(_read_state(path))
            if isinstance(record, dict):
                return record
        except (OSError, ValueError):
            continue
    return None


def _job_summary(job):
    summary = {"job_id": job["job_id"], "agent": job.get("agent"), "status": jobstore.effective_status(job),
               "elapsed_seconds": round(max(0, (job.get("finished_at") or time.time()) - job["started_at"]), 3)}
    if summary["status"] == "lost":
        summary["detail"] = "the bridge that started this job is no longer running; check the working directory for changes"
    return summary


def _jury_member_outputs(job):
    """Absolute paths of the jury members' full outputs, for a jury summary job or a juror."""
    group = job.get("jury_summary_for")
    if not group and job.get("plan_id") and job.get("task_id"):
        group = jury.group_id(job["plan_id"], job["task_id"])
    if not group:
        return []
    try:
        inputs = jobstore.job_dir(_data_dir(), group) / "inputs"
        return sorted(str(path.resolve()) for path in jury.member_output_paths(inputs))
    except (OSError, ValueError):
        return []


def _job_with_result(job, full=True):
    summary = _job_summary(job)
    chain_view = {}
    if summary["status"] in jobstore.TERMINAL:
        if job.get("plan_id"):
            keys = ("plan_id", "task_id", "member", "branch", "worktree", "base", "dirty",
                    "checks", "diff_stat", "outside_owned", "fix_job_id", "fix_round", "warnings", "finished_at")
            summary.update({key: job[key] for key in keys if key in job})
            tail = jobstore.chain_tail(_data_dir(), job)  # fix rounds and continuations that follow
            if tail is not None:
                tail_status = jobstore.effective_status(tail)
                if tail_status == "done":
                    # The latest job's checks and review state stand for the whole chain.
                    summary["checks"] = tail.get("checks")
                    chain_view = {"job_id": tail["job_id"], "review_fixes": tail.get("review_fixes")}
                else:
                    summary["successor"] = {"job_id": tail["job_id"], "status": tail_status}
            # A sibling or a continuation request from another bridge can add these later.
            persisted = jobstore.read_job(_data_dir(), job["job_id"]) or {}
            for key in ("jury_summary", "jury_summary_job_id", "jury_summary_error", "jury_degraded",
                        "jury_replaced_by", "jury_replacement_for",
                        "continued_from", "continued_by", "continue_suggested"):
                value = persisted.get(key, job.get(key)) if key in persisted or key in job else None
                # A restarted jury clears a member's fields that named an older summary.
                if value is not None:
                    summary[key] = value
        if members := _jury_member_outputs(job):
            summary["jury_member_outputs"] = members
        if not full and (compact := job.get("result_summary")):
            summary["result"] = {key: compact[key] for key in ("ok", "error", "output_chars")}
        elif result := job.get("result") or jobstore.read_result(_data_dir(), job["job_id"]):
            summary["result"] = result if full else _compact_job_result(result)
        if (successor := summary.get("successor")) is not None:
            verb = "is still running: wait for it" if successor["status"] == "running" else (
                f'ended {successor["status"]}: continue_job("{successor["job_id"]}", note=...) '
                "or fix a few lines yourself")
            summary["next"] = f'continuation {successor["job_id"]} {verb}'
        elif next_step := jobstore.next_step({**job, **summary, **chain_view}):
            summary["next"] = next_step
    return summary


@server.tool(structured_output=False)
async def check_agent_job(job_id: str, wait_seconds: int = 0, full: bool = True) -> str:
    """Check a job, optionally wait up to 240 seconds; full=False returns a compact result."""
    job = _find_job(job_id)
    if job is None:
        return _json_dumps({"error": "UNKNOWN_JOB_ID", "job_id": job_id})
    task = _JOB_TASKS.get(job_id)
    if job["status"] == "running" and wait_seconds > 0 and task and not task.done():
        await asyncio.wait({task}, timeout=min(wait_seconds, 240))
        job = _find_job(job_id)
    return _json_dumps(_job_with_result(job, full))


@server.tool(structured_output=False)
async def cancel_agent_job(job_id: str) -> str:
    """Cancel a background job and terminate its worker process tree."""
    job = _find_job(job_id)
    if job is None:
        return _json_dumps({"error": "UNKNOWN_JOB_ID", "job_id": job_id})
    task = _JOB_TASKS.get(job_id)
    if job["status"] == "running" and task and not task.done():
        if job.get("_finalizing"):
            return _json_dumps({**_job_with_result(job), "note": "finalizing: checks are running; cancel ignored"})
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return _json_dumps(_job_with_result(_find_job(job_id)))


@server.tool(structured_output=False)
async def list_agent_jobs(all_processes: bool = False) -> str:
    """List background jobs with status and elapsed seconds; optionally include other bridge processes."""
    records = jobstore.list_jobs(_data_dir()) if all_processes else _JOBS.values()
    jobs = [_job_summary(job) for job in records]
    return _json_dumps({"count": len(jobs), "jobs": jobs})


@server.tool(structured_output=False)
async def peek_agent_job(job_id: str, lines: int = 40) -> str:
    """Read the latest worker messages, tool calls and errors for a background job."""
    lines = max(0, min(int(lines), 200))
    job = _find_job(job_id)
    if job is None:
        return _json_dumps({"error": "UNKNOWN_JOB_ID", "job_id": job_id})
    agent = job["agent"]
    status = jobstore.effective_status(job)
    events_path, _ = jobstore.output_paths(_data_dir(), job_id)
    preview = peek(agent, events_path, lines=lines)
    # Only the old json format holds back all output; stream-json simply has no events yet.
    if (agent == "claude" and status == "running" and preview["format"] == "empty"
            and _load_config().get("claude_output_format", "stream-json") == "json"):
        preview = {"format": "claude-json", "events": ["output arrives when the job ends"] if lines > 0 else []}
    return _json_dumps({"job_id": job_id, "agent": agent, "status": status,
                        "format": preview["format"], "events": preview["events"]})


def main() -> None:
    if BRIDGE_VERSION == "0.5.0":
        try:
            _archive_delegation_logs()
        except Exception as exc:  # never block startup; the missing marker retries next time
            _report_state_write(exc, "log")
    _append_log({"t": _utc_now(), "type": "server_start", "version": BRIDGE_VERSION,
                 "pid": os.getpid(), "ppid": os.getppid(), "depth": CURRENT_DEPTH, "max_depth": MAX_DEPTH})
    server.run()


if __name__ == "__main__":
    main()
