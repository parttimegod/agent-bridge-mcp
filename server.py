"""agent-bridge-mcp: unified parallel cross-agent orchestrator MCP server.

Allows one orchestrator (Claude Code, Codex, or Antigravity) to delegate tasks
in parallel to the other AI coding agents plus local Ollama/OpenCode workers
to maximize speed and save frontier tokens.
"""
from __future__ import annotations

import asyncio
import json
import ctypes
import errno
from contextlib import contextmanager
import hashlib
import inspect
import re
import statistics
import subprocess
from datetime import datetime, timedelta, timezone
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import budget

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
CONFIG_PATH = Path(os.environ.get("AGENT_BRIDGE_CONFIG_PATH", PROJECT_DIR / "config.json"))
_CONFIG_ERROR = ""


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


def _home_dir() -> Path:
    for key in ("AGENT_BRIDGE_HOME", "AI_CODING_ROOT"):
        raw = os.environ.get(key, "").strip()
        if raw:
            p = Path(os.path.expandvars(os.path.expanduser(raw)))
            return p if p.is_absolute() else (PROJECT_DIR / p)
    cfg_home = _load_config().get("home_dir")
    if isinstance(cfg_home, str) and cfg_home.strip():
        p = Path(os.path.expandvars(os.path.expanduser(cfg_home.strip())))
        return p if p.is_absolute() else (PROJECT_DIR / p)
    return PROJECT_DIR


_IMPORT_ENV_HOME = (
    os.environ.get("AGENT_BRIDGE_HOME", "").strip(),
    os.environ.get("AI_CODING_ROOT", "").strip(),
)
_IMPORT_AI_CODING_ROOT = _home_dir()
AI_CODING_ROOT = _IMPORT_AI_CODING_ROOT


def _effective_home_dir() -> Path:
    if AI_CODING_ROOT != _IMPORT_AI_CODING_ROOT:
        return AI_CODING_ROOT
    current_env = (
        os.environ.get("AGENT_BRIDGE_HOME", "").strip(),
        os.environ.get("AI_CODING_ROOT", "").strip(),
    )
    cfg_home = _load_config().get("home_dir")
    if current_env != _IMPORT_ENV_HOME or (isinstance(cfg_home, str) and cfg_home.strip()):
        return _home_dir()
    return AI_CODING_ROOT


OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
if OLLAMA_BASE_URL.endswith("/v1"):
    OLLAMA_API_ROOT = OLLAMA_BASE_URL[:-3]
else:
    OLLAMA_API_ROOT = OLLAMA_BASE_URL

BRIDGE_VERSION = "0.4.0"
MAX_DEPTH = int(os.environ.get("AGENT_BRIDGE_MAX_DEPTH", "1"))
CURRENT_DEPTH = int(os.environ.get("AGENT_BRIDGE_DEPTH", "0"))
ALLOWED_CODEX_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
ALLOWED_CLAUDE_MODES = {"read", "edit", "auto", "manual", "dontAsk", "bypassPermissions"}
ALLOWED_AGY_MODES = {"plan", "accept-edits", "auto"}

DEFAULT_ALLOWED_MODES = {
    "codex": ["read-only", "workspace-write"],
    "claude": ["read", "edit", "auto", "manual", "dontAsk"],
    "antigravity": ["plan", "accept-edits"],
    "local": ["fast", "workspace", "workspace-write"],
}
_LOOP_PRIMITIVES: dict[int, dict[str, Any]] = {}
_WINDOWS_JOB = None


def _loop_primitive(name, factory):
    loop = asyncio.get_running_loop()
    entry = _LOOP_PRIMITIVES.setdefault(id(loop), {"loop": loop})
    if name not in entry:
        entry[name] = factory()
    return entry[name]


def _gpu_lock():
    return _loop_primitive("gpu", asyncio.Lock)

_JOBS: dict[str, dict[str, Any]] = {}
_JOB_TASKS: dict[str, asyncio.Task[dict[str, Any]]] = {}

DELEGATION_GUARD_HEADER = (
    "[Subagent Boundary] You were invoked as a delegated worker via agent-bridge. "
    "Complete the task directly and do NOT re-delegate via agent-bridge or local-llm."
    " Do not spawn subagents or background agents."
)

server = FastMCP("agent-bridge-mcp")

TEAM_DEFAULTS = {
    "codex": ("gpt-6.2-astra", "gpt-6.2-sol"),
    "antigravity": ("gemini-4-argon-high", "gemini-4-hydrogen-high"),
}


def _team_models(agent, config):
    head, worker = TEAM_DEFAULTS[agent]
    return {"head": config.get(f"{agent}_team_model", head),
            "worker": config.get(f"{agent}_team_worker_model", worker)}


def _worker_prompt(agent, prompt, team, worker=""):
    header = DELEGATION_GUARD_HEADER
    if team:
        worker = worker or _team_models(agent, _load_config())["worker"]
        header = ("[Team lead] An orchestrator gave you this job. Where its parts are independent, "
                  "do it with your own built-in sub-agents: split it, give each part to a sub-agent "
                  f"(use {worker} for them unless the task names another), check their work, and "
                  "answer in the requested format. Never call agent-bridge or local-llm tools, "
                  "and never start another top-level agent.")
    return f"{header}\n\n{prompt}"


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _default_local_model() -> str:
    env_val = os.environ.get("AGENT_BRIDGE_LOCAL_MODEL", "").strip()
    if env_val:
        return env_val
    cfg = _load_config()
    cfg_val = str(cfg.get("default_local_model") or "").strip()
    return cfg_val or "qwen3.5:9b"


def _default_context_length() -> int:
    cfg = _load_config()
    return int(os.environ.get("OLLAMA_CONTEXT_LENGTH", cfg.get("ollama_context_length", 32768)))


def _local_worker_rules() -> str:
    """Rules prepended to local workspace prompts (OpenCode v2 here ignores a global AGENTS.md)."""
    raw = str(_load_config().get("local_worker_rules_file") or "local_worker_rules.md").strip()
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_DIR / path
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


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


_ALLOWED_CMD_RE = re.compile(r"^[A-Za-z0-9._/\\][A-Za-z0-9._/\\ =+@:-]*$")
FORBIDDEN_PROMPT_PREFIXES = (
    ".claude", ".codex", ".gemini", ".ssh", ".antigravity",
    ".aws", ".azure", ".gnupg", ".kube", ".docker",
)
FORBIDDEN_PROMPT_NAMES = {
    ".npmrc", ".netrc", "_netrc", ".pypirc", ".git-credentials", ".envrc",
}


def _validate_allowed_commands(raw: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Invalid field: allowed_commands")
    entries = [part.strip() for part in raw.split(",") if part.strip()]
    if len(entries) > 20:
        raise ValueError("Invalid field: allowed_commands")
    for entry in entries:
        if len(entry) > 80 or not _ALLOWED_CMD_RE.fullmatch(entry):
            raise ValueError("Invalid field: allowed_commands")
    return entries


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
            home_root = _effective_home_dir()
            target = str(home_root if home_root.is_dir() else PROJECT_DIR)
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


def _opencode_version_key(path: Path) -> tuple[tuple[int, ...], str]:
    folder = path.parent.name
    ver_part = folder.partition("-")[0]
    nums = tuple(int(x) for x in re.findall(r"\d+", ver_part))
    return (nums, folder)


def _resolve_opencode_v2() -> str | None:
    override = os.environ.get("OPENCODE_V2_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    raw_cfg = _load_config().get("opencode_path")
    cfg_path = raw_cfg.strip() if isinstance(raw_cfg, str) else ""
    if cfg_path:
        expanded = Path(os.path.expandvars(os.path.expanduser(cfg_path)))
        if expanded.is_file():
            return str(expanded)
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cli_root = Path(appdata) / "ai.opencode.desktop" / "cli"
        if cli_root.is_dir():
            candidates = sorted(
                (p for p in cli_root.glob("*/opencode-cli.exe") if p.is_file()),
                key=_opencode_version_key,
                reverse=True,
            )
            if candidates:
                return str(candidates[0])
    return shutil.which("opencode-cli")


def _resolve_opencode() -> str | None:
    override = os.environ.get("OPENCODE_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    v2_bin = _resolve_opencode_v2()
    if v2_bin:
        return v2_bin
    local_bin = _effective_home_dir() / "bin" / "opencode" / ("opencode.exe" if os.name == "nt" else "opencode")
    if local_bin.is_file():
        return str(local_bin)
    return shutil.which("opencode")


def _is_opencode_v2(opencode_bin: str) -> bool:
    name = Path(opencode_bin).name.lower()
    return "opencode-cli" in name or os.environ.get("OPENCODE_FORCE_V2") == "1"


def _ensure_ollama() -> dict[str, Any]:
    helpers_dir = _effective_home_dir() / "helpers"
    if not (helpers_dir / "ensure_ollama.py").is_file():
        return {"ok": True, "managed": False}
    try:
        if str(helpers_dir) not in sys.path:
            sys.path.insert(0, str(helpers_dir))
        from ensure_ollama import ensure_ollama_running  # type: ignore[import-not-found]
        kwargs = {"base_url": f"{OLLAMA_API_ROOT}/v1", "context_length": _default_context_length()}
        signature = inspect.signature(ensure_ollama_running)
        supports_kwargs = any(p.kind == p.VAR_KEYWORD for p in signature.parameters.values())
        cfg = _load_config()
        for key, value in (("wait_seconds", cfg.get("ollama_start_wait_seconds", 60)),
                           ("takeover", cfg.get("ollama_takeover", "never"))):
            if supports_kwargs or key in signature.parameters:
                kwargs[key] = value
        return ensure_ollama_running(**kwargs)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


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
                          env_extra=None, env_remove_prefixes=()) -> dict[str, Any]:
    started = time.monotonic()
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        try:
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
            stdout.seek(0)
            stderr.seek(0)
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
    parsed = _extract_last_json_object(res.get("stdout", ""))
    result = _process_result(res, "claude")
    result["meta"] = {"profile": _claude_profile_dir() or "orchestrator"}
    if parsed is None:
        result["output"] = res.get("stdout", "").strip()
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
                    for key, value in _usage(model_usage, mapping).items():
                        usage[key] = usage.get(key, 0) + value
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
        result["detail"] = (result.get("detail", "") + " Log in to the worker profile: set CLAUDE_CONFIG_DIR to that profile folder, run 'claude /login', then clear the cooldown.")
    return result


def _parse_agy_output(res: dict[str, Any]) -> dict[str, Any]:
    parsed = _extract_last_json_object(res.get("stdout", ""))
    result = _process_result(res, "antigravity")
    if parsed is not None and ("status" in parsed or "response" in parsed or "error" in parsed):
        result["output"] = str(parsed.get("response") or "").strip()
        result["ok"] = result["ok"] and not parsed.get("error") and str(parsed.get("status", "SUCCESS")).upper() == "SUCCESS"
        result["session_id"] = parsed.get("conversation_id")
        result["meta"] = {k: parsed[k] for k in ("status", "num_turns", "finished_reason") if parsed.get(k) is not None}
        result["usage"] = _usage(parsed.get("usage") or {},
                                  {"input_tokens": "input", "output_tokens": "output", "cache_read_tokens": "cache_read"})
        warnings = []
        denied = parsed.get("denied_actions") or []
        if denied:
            warnings.append(f"{len(denied)} action(s) denied: " + str(denied)[:400])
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


def _parse_opencode_output(res: dict[str, Any]) -> dict[str, Any]:
    result = _process_result(res, "local")
    events = _json_events(res.get("stdout", ""))
    texts, errors = [], []
    calls = 0
    for event in events:
        result["session_id"] = event.get("sessionID") or result.get("session_id")
        kind = event.get("type")
        if kind == "text":
            texts.append(str((event.get("part") or {}).get("text", "")))
        elif kind == "tool_use":
            calls += 1
        elif kind == "error":
            error = event.get("error")
            errors.append(str(error.get("message") or error.get("type")) if isinstance(error, dict) else str(error or event.get("message") or "opencode error"))
    result["output"] = "".join(texts).strip() if events else res.get("stdout", "").strip()
    result["meta"] = {"tool_calls": calls}
    result["warnings"].extend([line[:400] for line in res.get("stderr", "").splitlines() if "auto-rejecting" in line.lower()][:5])
    if not result["ok"] or (errors and not result["output"]):
        _failure(result, "; ".join(errors) or res.get("stderr"), res, res.get("error"))
    else:
        result["warnings"].extend(_error_warnings(errors))
    return result


def _error_warnings(errors):
    return list(dict.fromkeys(str(message)[:300] for message in errors
                             if message and "is deprecated" not in str(message).lower()))[:5]


def _ollama_chat_sync(
    model: str,
    prompt: str,
    system: str,
    temperature: float,
    max_tokens: int,
    timeout_seconds: int,
    think: bool | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {
            "num_ctx": _default_context_length(),
            "temperature": temperature,
            "num_predict": max_tokens,
        },
    }
    if model.lower().startswith("gpt-oss"):
        payload["think"] = "low" if (think is None or think is False) else think
    elif think is not None:
        payload["think"] = think
    else:
        payload["think"] = False

    req = urllib.request.Request(
        f"{OLLAMA_API_ROOT}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(10, int(timeout_seconds))) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "agent": "local",
            "model": model,
            "error": "OLLAMA_REQUEST_FAILED",
            "detail": str(exc),
            "duration_seconds": round(time.monotonic() - started, 3),
        }

    msg = data.get("message") or {}
    content = str(msg.get("content") or "")
    thinking = str(msg.get("thinking") or "")
    done_reason = data.get("done_reason")
    eval_count = data.get("eval_count")
    eval_ns = data.get("eval_duration") or 0
    tok_per_sec = round(eval_count / (eval_ns / 1e9), 1) if eval_count and eval_ns > 0 else None
    empty_limit = (not content.strip()) and done_reason == "length"
    res_obj: dict[str, Any] = {
        "ok": not empty_limit,
        "error": None,
        "_started": True,
        "usage": _usage(data, {"prompt_eval_count": "input", "eval_count": "output"}),
        "agent": "local",
        "model": data.get("model") or model,
        "models_used": [data["model"]] if data.get("model") else [],
        "output": content,
        "meta": {
            "tokens_per_sec": tok_per_sec,
            "thinking_chars": len(thinking),
            "done_reason": done_reason,
        },
        "duration_seconds": round(time.monotonic() - started, 3),
    }
    if empty_limit:
        res_obj["error"] = "EMPTY_OUTPUT_TOKEN_LIMIT"
        res_obj["detail"] = "Model exhausted max_tokens during thinking before producing content. Increase max_tokens."
    return res_obj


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


async def _run_codex(prompt, cwd="", model="", sandbox="read-only", reasoning_effort="",
                     approve_for_me=False, timeout_seconds=300, mcp_servers="", team=False, team_worker=""):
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
        for name in sorted(set(_codex_mcp_names()) | {"agent-bridge", "local-llm"}):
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
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"', "-o", str(output_path)])
        if model:
            cmd.extend(["-m", model])
        if approve_for_me:
            cmd.append("--approve-for-me")
        cmd.append("-")
        res = await _run_subprocess(cmd, resolved_cwd, _worker_prompt("codex", prompt, team, team_worker),
                                    timeout_seconds, env_remove_prefixes=_strip_prefixes())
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
                      allowed_commands="", session_id=""):
    session = resume_session_id or session_id or str(uuid.uuid4())
    profile = _claude_profile_dir()
    base = {"ok": False, "agent": "claude", "session_id": session,
            "meta": {"profile": profile or "orchestrator"}}
    error = _validate_arguments(model=model, permission_mode=permission_mode, effort=effort,
                                resume_session_id=resume_session_id, session_id=session)
    if error:
        return {**base, **error}
    try:
        command_prefixes = _validate_allowed_commands(allowed_commands)
    except ValueError:
        return {**base, "ok": False, "error": "INVALID_ARGUMENT", "detail": "Invalid field: allowed_commands"}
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
    tools = cfg.get("claude_tools", {"read": "Read,Grep,Glob,Bash", "write": "Read,Grep,Glob,Bash,Edit,Write"})
    cmd = [binary, "-p", "--output-format", "json", "--permission-mode",
           {"read": "dontAsk", "edit": "acceptEdits"}.get(mode, mode),
           "--tools", tools.get("read" if mode == "read" else "write",
                                "Read,Grep,Glob,Bash" if mode == "read" else "Read,Grep,Glob,Bash,Edit,Write")]
    allowed_tools = ["Read", "Grep", "Glob"] if mode == "read" else []
    for prefix in command_prefixes:
        allowed_tools.extend([f"Bash({prefix})", f"Bash({prefix} *)"])
    if allowed_tools:
        cmd.extend(["--allowedTools", ",".join(allowed_tools)])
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
                                env_extra=extra, env_remove_prefixes=remove)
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
        readers["antigravity"] = lambda: budget.read_antigravity([agy], env)
    codex = _resolve_codex_cmd()
    if codex:
        readers["codex"] = lambda: budget.read_codex(codex, env, kill=_kill_tree_sync)
    claude = _resolve_claude()
    if claude and _claude_profile_dir():  # never read the orchestrator's own account
        extra, remove = _claude_worker_env()
        claude_env = _child_env(extra, remove)
        cwd = str(_data_dir())
        readers["claude"] = lambda: budget.read_claude([claude], claude_env, cwd)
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


def _budget_report(state=None, own=None):
    return budget.build_report(_budget_state() if state is None else state, own, time.time(), _load_config())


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


def _antigravity_model(model):
    if model:
        return model
    cooldowns = _load_cooldowns()
    models = _load_config().get("antigravity_models", [])
    if isinstance(models, list):
        return next((str(m) for m in models if m and f"antigravity:{m}" not in cooldowns), "")
    return ""


async def _run_antigravity(prompt, cwd="", model="", mode="plan", effort="",
                           timeout_seconds=300, resume_session_id="", team=False, team_worker=""):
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
    cmd = [binary, "--mode", mode, "--output-format", "json",
           "--print-timeout", f"{max(10, int(timeout_seconds))}s", "--add-dir", resolved_cwd,
           "--settings", json.dumps({"permissions": {"deny": ["mcp(agent-bridge/*)", "mcp(local-llm/*)"]}})]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    if resume_session_id:
        cmd.extend(["--conversation", resume_session_id])
    res = await _run_subprocess(cmd, resolved_cwd, _worker_prompt("antigravity", prompt, team, team_worker),
                                timeout_seconds + 15, env_remove_prefixes=_strip_prefixes())
    return _parse_agy_output(res)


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
    env_val = os.environ.get("AGENT_BRIDGE_DATA_DIR", "").strip()
    cfg_val = _load_config().get("data_dir")
    raw = env_val or (cfg_val.strip() if isinstance(cfg_val, str) else "")
    if raw:
        path = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not path.is_absolute():
            path = PROJECT_DIR / path
    else:
        path = PROJECT_DIR / "data"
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


async def _run_local(prompt, cwd="", model="", mode="fast", system="", temperature=0.2,
                     max_tokens=4096, think=None, timeout_seconds=300):
    error = _validate_arguments(model=model, mode=mode)
    if error:
        return error
    mode = (mode or "fast").strip().lower()
    if mode not in DEFAULT_ALLOWED_MODES["local"]:
        return {"ok": False, "error": "INVALID_MODE", "allowed": DEFAULT_ALLOWED_MODES["local"]}
    chosen = model or (_load_config().get("default_local_workspace_model") if mode != "fast" else "") or _default_local_model()
    rules = _local_worker_rules() if mode != "fast" else ""
    worker_prompt = f"{DELEGATION_GUARD_HEADER}\n\n" + (f"{rules}\n\n" if rules else "") + prompt
    if mode != "fast" and len(worker_prompt) > 24000:
        return {"ok": False, "error": "PROMPT_TOO_LONG",
                "detail": "put the material in a file inside cwd and name the file in the prompt"}
    async with _gpu_lock():
        ensured = await asyncio.to_thread(_ensure_ollama)
        if not ensured.get("ok", True):
            return {"ok": False, "error": "OLLAMA_UNAVAILABLE", "detail": str(ensured.get("error") or ensured.get("detail") or "")}
        if mode == "fast":
            request = asyncio.create_task(asyncio.to_thread(
                _ollama_chat_sync, chosen, prompt, system or DELEGATION_GUARD_HEADER,
                temperature, max_tokens, timeout_seconds, think))
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(request)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
            if cancelled:
                raise asyncio.CancelledError
            return result
        resolved_cwd, error = _validate_cwd(cwd)
        if error:
            return error
        binary = _resolve_opencode()
        if not binary:
            return {"ok": False, "error": "OPENCODE_NOT_FOUND"}
        write = mode == "workspace-write"
        effect = "allow" if write else "deny"
        profile = _data_dir() / "local-profile"
        for name in ("data", "state", "cache", "config", "home", "tmp", "appdata", "localappdata"):
            (profile / name).mkdir(parents=True, exist_ok=True)
        extra = {"XDG_DATA_HOME": str(profile / "data"), "XDG_STATE_HOME": str(profile / "state"),
                 "XDG_CACHE_HOME": str(profile / "cache"), "XDG_CONFIG_HOME": str(profile / "config"),
                 "HOME": str(profile / "home"), "USERPROFILE": str(profile / "home"),
                 "APPDATA": str(profile / "appdata"), "LOCALAPPDATA": str(profile / "localappdata"),
                 "TMP": str(profile / "tmp"), "TEMP": str(profile / "tmp"),
                 "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1"}
        home = extra["HOME"]
        if len(home) >= 2 and home[1] == ":":
            extra.update(HOMEDRIVE=home[:2], HOMEPATH=home[2:])
        if _is_opencode_v2(binary):
            config = {
                "$schema": "https://opencode.ai/config.json", "model": f"ollama/{chosen}", "default_agent": "bridgeworker",
                "providers": {"ollama": {"settings": {"baseURL": f"{OLLAMA_API_ROOT}/v1"},
                                           "models": {chosen: {"limit": {"context": _default_context_length(), "output": max_tokens}}}}},
                "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                             {"action": "provider.use", "resource": "ollama", "effect": "allow"}],
                "websearch": False,
                "agents": {"bridgeworker": {"mode": "primary", "model": f"ollama/{chosen}", "steps": 24,
                    "permissions": [{"action": action, "resource": "*", "effect": value}
                                    for action, value in (("subagent", "deny"), ("edit", effect), ("shell", effect),
                                                          ("external_directory", "deny"))]}}}
            cmd = [binary, "run", "--standalone", "--agent", "bridgeworker", "--model", f"ollama/{chosen}",
                   "--format", "json", worker_prompt]
        else:
            config = {"provider": {"ollama-local": {"npm": "@ai-sdk/openai-compatible",
                "name": "Ollama Local", "options": {"baseURL": f"{OLLAMA_API_ROOT}/v1"},
                "models": {chosen: {"name": chosen, "tool_call": True,
                                    "limit": {"context": _default_context_length(), "output": max_tokens}}}}},
                "model": f"ollama-local/{chosen}",
                "permission": {"*": "allow", "edit": effect, "bash": effect, "shell": effect,
                               "task": "deny", "external_directory": "deny"}}
            cmd = [binary, "run", "--pure", "--dir", resolved_cwd, "--format", "json",
                   "--model", f"ollama-local/{chosen}", worker_prompt]
            extra["OPENCODE_DISABLE_LSP_DOWNLOAD"] = "true"
        extra["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        res = await _run_subprocess(cmd, resolved_cwd, "", timeout_seconds, env_extra=extra,
                                    env_remove_prefixes=(*_strip_prefixes(), "OPENCODE_"))
        return _parse_opencode_output(res)


TASK_KEYS = {
    "agent", "prompt", "prompt_file", "id", "cwd", "model", "mode", "permission_mode",
    "sandbox", "effort", "reasoning_effort", "timeout_seconds", "approve_for_me", "system",
    "temperature", "max_tokens", "think", "resume_session_id", "max_budget_usd",
    "allowed_commands", "mcp_servers", "team",
}


def _write_capable(agent, mode):
    if agent == "local":
        return mode == "workspace-write"
    return mode != {"codex": "read-only", "claude": "read", "antigravity": "plan"}.get(agent)


class _PreparedCall(dict):
    """Validated call, reusable by a background runner without rereading prompt_file."""


def _is_within_root(file_path: Path, root_dir: Path) -> bool:
    try:
        norm_file = os.path.normcase(str(file_path))
        norm_root = os.path.normcase(str(root_dir))
        return norm_file != norm_root and os.path.commonpath([norm_file, norm_root]) == norm_root
    except ValueError:
        return False


def _usable_prompt_root(raw_dir: Any) -> Path | None:
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    expanded = Path(os.path.expandvars(os.path.expanduser(raw_dir.strip())))
    root = expanded.resolve(strict=False)
    norm_root = os.path.normcase(str(root))
    anchor = Path(root.anchor).resolve(strict=False) if root.anchor else root
    if root == root.parent or norm_root == os.path.normcase(str(anchor)):
        return None
    home = Path.home().resolve(strict=False)
    norm_home = os.path.normcase(str(home))
    if norm_root == norm_home or _is_within_root(home, root):
        return None
    return root


def _read_prompt_file(prompt_file: Any, cwd: str = "") -> str:
    path = Path(prompt_file)
    if not path.is_absolute():
        raise ValueError("prompt_file must be an absolute file of at most 200000 bytes")
    resolved = path.resolve(strict=False)
    allowed_roots: list[Path] = []
    cwd_root = _usable_prompt_root(cwd)
    if cwd_root is not None:
        allowed_roots.append(cwd_root)
    temp_dir = tempfile.gettempdir()
    if temp_dir:
        allowed_roots.append((Path(temp_dir) / "agent-bridge").resolve(strict=False))
    cfg_roots = _load_config().get("prompt_file_roots") or []
    if isinstance(cfg_roots, list):
        for entry in cfg_roots:
            cfg_root = _usable_prompt_root(entry)
            if cfg_root is not None:
                allowed_roots.append(cfg_root)
    if not any(_is_within_root(resolved, root) for root in allowed_roots):
        raise ValueError("prompt_file is outside the allowed folders")
    for candidate in (path, resolved):
        if any(part.lower().startswith(FORBIDDEN_PROMPT_PREFIXES) for part in candidate.parts):
            raise ValueError("prompt_file is outside the allowed folders")
        name_low = candidate.name.lower()
        if (
            name_low in FORBIDDEN_PROMPT_NAMES
            or name_low.startswith(".env")
            or name_low.endswith(".env")
        ):
            raise ValueError("prompt_file is outside the allowed folders")
    if not resolved.is_file() or resolved.stat().st_size > 200000:
        raise ValueError("prompt_file must be an absolute file of at most 200000 bytes")
    raw_bytes = resolved.read_bytes()
    if len(raw_bytes) > 200000:
        raise ValueError("prompt_file exceeds 200000 bytes")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("prompt_file must be valid UTF-8") from exc


def _prepare(agent, prompt, params, *, delegation_id=None):
    agent = str(agent or "").strip().lower()
    original_agent = agent
    agent = {"agy": "antigravity", "gemini": "antigravity", "ollama": "local",
             "opencode": "local"}.get(agent, agent)
    prepared = _PreparedCall({
        "id": delegation_id or uuid.uuid4().hex[:10], "agent": agent,
        "model": str(params.get("model") or ""), "mode": "", "prompt": str(prompt or ""),
        "cwd": str(params.get("cwd") or ""), "warnings": [], "params": {},
    })
    def fail(error, detail="", **extra):
        return {**prepared, "ok": False, "error": error, "detail": detail, **extra}
    team = params.get("team", False)
    if not isinstance(team, bool):
        return fail("INVALID_ARGUMENT", "team must be a boolean")
    if team and agent not in TEAM_DEFAULTS:
        return fail("INVALID_ARGUMENT", "team mode exists only for codex and antigravity")
    prepared["team"] = team
    report = _budget_report() if agent in BUDGET_DEPARTMENTS else None
    pick = _antigravity_pick(report) if agent == "antigravity" else None
    if team:
        prepared["team_worker"] = _team_models(agent, _load_config())["worker"]
    if not prepared["model"]:
        if team:
            prepared["model"] = _team_models(agent, _load_config())["head"]
            if pick:
                prepared["model"] = pick["team_head"]
                prepared["team_worker"] = pick["team_worker"]
        elif pick:
            prepared["model"] = pick["single"]
        elif agent == "codex":
            prepared["model"] = _load_config().get("codex_default_model", "")
    if agent not in DEFAULT_ALLOWED_MODES:
        return fail("UNKNOWN_AGENT")
    if agent == "claude":
        prepared["session_id"] = str(params.get("resume_session_id") or uuid.uuid4())
    argument_error = _validate_arguments(model=prepared["model"], **{field: params.get(field) for field in
        ("effort", "reasoning_effort", "mode", "permission_mode", "sandbox", "resume_session_id")})
    if argument_error:
        return fail(argument_error["error"], argument_error["detail"])
    if params.get("allowed_commands") not in (None, ""):
        try:
            _validate_allowed_commands(params.get("allowed_commands"))
        except ValueError:
            return fail("INVALID_ARGUMENT", "Invalid field: allowed_commands")
    prompt_file = params.get("prompt_file")
    if prompt_file:
        try:
            text = _read_prompt_file(prompt_file, prepared["cwd"])
            prepared["prompt"] += ("\n\n" if prepared["prompt"] else "") + text
        except (OSError, ValueError, TypeError) as exc:
            return fail("PROMPT_FILE_INVALID", str(exc))
    prepared["prompt"] = prepared["prompt"].replace("\x00", "")
    if not prepared["prompt"].strip():
        return fail("EMPTY_PROMPT")
    unknown = sorted(set(params) - TASK_KEYS)
    if unknown:
        prepared["warnings"].append(f"ignored unknown keys: {unknown}")
    p = prepared["params"]
    defaults = {"timeout_seconds": 300, "temperature": 0.2, "max_tokens": 4096,
                "max_budget_usd": 0.0, "approve_for_me": False, "think": None,
                "effort": "", "system": "", "resume_session_id": "",
                "allowed_commands": "", "mcp_servers": ""}
    for field, default in defaults.items():
        value = params.get(field)
        if field == "effort":
            value = value or params.get("reasoning_effort")
        if value is None or value == "":
            value = default
        try:
            if field in {"timeout_seconds", "max_tokens"}:
                value = max(1, int(value))
            elif field in {"temperature", "max_budget_usd"}:
                value = float(value)
            elif field in {"approve_for_me", "think"}:
                if value is not None and not isinstance(value, bool):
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
    default_mode = {"codex": "read-only", "claude": "read", "antigravity": "plan", "local": "fast"}[agent]
    mode = params.get("mode") or params.get("permission_mode") or params.get("sandbox") or default_mode
    if original_agent == "opencode":
        mode = "workspace"
    mode = str(mode).strip()
    if agent == "claude":
        mode = {"plan": "read", "acceptEdits": "edit", "default": "manual"}.get(mode, mode)
    if agent == "local":
        mode = mode.lower()
    valid = {"codex": ALLOWED_CODEX_SANDBOXES, "claude": ALLOWED_CLAUDE_MODES,
             "antigravity": ALLOWED_AGY_MODES, "local": set(DEFAULT_ALLOWED_MODES["local"])}[agent]
    prepared["mode"] = mode
    if mode not in valid:
        return fail("INVALID_MODE", allowed=sorted(valid))
    allowed = _load_config().get("allowed_modes", DEFAULT_ALLOWED_MODES).get(agent, DEFAULT_ALLOWED_MODES[agent])
    if mode not in allowed:
        return fail("MODE_NOT_ALLOWED", allowed=allowed)
    if agent == "antigravity":
        prepared["selected_model"] = _antigravity_model(prepared["model"])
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
    path = Path(cwd)
    home = Path.home().resolve()
    broad = path == home or path == Path(path.anchor)
    sensitive = any(path == home / name or home / name in path.parents
                    for name in (".claude", ".claude-pro", ".codex", ".gemini"))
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
                     "thinking_chars", "permission_denials", "effort", "profile", "tool_calls", "subagent_calls"}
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
              ".pytest_cache", ".idea", ".vs", "Library", "Temp", "obj", "dist", "build"}


def _snapshot_tree_sync(cwd):
    files = {}
    try:
        data_dir = _data_dir().resolve()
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
                        if in_data_dir(Path(cwd) / relative):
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
                warnings.append("UNEXPECTED_FILE_CHANGES: a read-only run changed files")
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
        for name, days in (("outputs", 14), ("jobs", 7)):
            for path in (root / name).glob("*"):
                try:
                    if path.is_file() and time.time() - path.stat().st_mtime > days * 86400:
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
    if agent == "codex":
        return await _run_codex(**common, sandbox=prepared["mode"], reasoning_effort=p["effort"],
                                approve_for_me=p["approve_for_me"], mcp_servers=p["mcp_servers"], team=prepared["team"],
                                team_worker=prepared.get("team_worker", ""))
    if agent == "claude":
        return await _run_claude(**common, permission_mode=prepared["mode"], effort=p["effort"],
                                 resume_session_id=p["resume_session_id"], max_budget_usd=p["max_budget_usd"],
                                 allowed_commands=p["allowed_commands"], session_id=prepared.get("session_id", ""))
    if agent == "antigravity":
        common["model"] = prepared.get("selected_model", prepared["model"])
        return await _run_antigravity(**common, mode=prepared["mode"], effort=p["effort"],
                                      resume_session_id=p["resume_session_id"], team=prepared["team"],
                                      team_worker=prepared.get("team_worker", ""))
    return await _run_local(**common, mode=prepared["mode"], system=p["system"],
                            temperature=p["temperature"], max_tokens=p["max_tokens"], think=p["think"])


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
    if not prepared.get("error"):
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


REFUSAL_ERRORS = {
    "EMPTY_PROMPT", "PROMPT_FILE_INVALID", "UNKNOWN_AGENT", "INVALID_TASK", "RECURSION_LIMIT_REACHED",
    "INVALID_CWD", "CWD_REQUIRED", "CWD_NOT_ALLOWED", "CWD_BUSY", "INVALID_MODE", "MODE_NOT_ALLOWED",
    "WORKER_PROFILE_MISSING", "BINARY_NOT_FOUND", "OPENCODE_NOT_FOUND", "PROMPT_TOO_LONG",
    "SPAWN_FAILED", "COOLDOWN", "OLLAMA_UNAVAILABLE", "INVALID_ARGUMENT", "LOCK_UNAVAILABLE",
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
async def record_outcome(delegation_id: str, verdict: str, note: str = "") -> str:
    """Record whether a delegation was accepted, fixed, or rejected."""
    allowed = ["accepted", "fixed", "rejected"]
    if verdict not in allowed:
        return _json_dumps({"ok": False, "error": "INVALID_VERDICT", "allowed": allowed})
    known = any(entry.get("id") == delegation_id and "agent" in entry for entry in _read_logs())
    _append_log({"t": _utc_now(), "type": "outcome", "id": delegation_id, "verdict": verdict, "note": note[:300]})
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


def _read_notes():
    notes, agent, remaining = {}, None, 2000
    try:
        for line in _notes_path().read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                agent = line[3:].strip().lower()
                continue
            if agent not in {"local", "codex", "antigravity", "claude", "general"}:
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
    """Add a dated note under local, codex, antigravity, claude, or general; newest first."""
    agent = agent.strip().lower()
    allowed = ["local", "codex", "antigravity", "claude", "general"]
    if agent not in allowed:
        return _json_dumps({"ok": False, "error": "UNKNOWN_AGENT", "allowed": allowed})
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
        text = " ".join(note[:400].splitlines())
        lines.insert(index + 1, f"- {datetime.now().date().isoformat()} {text}")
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


def _ollama_status():
    try:
        with urllib.request.urlopen(f"{OLLAMA_API_ROOT}/api/tags", timeout=1.5) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
            return True, [str(m["name"]) for m in payload.get("models", []) if m.get("name")]
    except Exception:
        return False, []


@server.tool(structured_output=False)
async def bridge_status(verbose: bool = False) -> str:
    """Report worker availability, active cooldowns, recent stats, and notes; verbose adds config."""
    cfg = _load_config()
    config_error = _CONFIG_ERROR
    claude, codex, agy, opencode = _resolve_claude(), _resolve_codex_cmd(), _resolve_agy(), _resolve_opencode()
    profile = "separate" if _claude_profile_dir() else ("orchestrator" if cfg.get("claude_allow_orchestrator_account") else "missing")
    reachable, models = await asyncio.to_thread(_ollama_status)
    workers = {"claude": {"available": claude is not None, "profile": profile},
               "codex": {"available": codex is not None}, "antigravity": {"available": agy is not None},
               "local": {"opencode": opencode is not None, "ollama_reachable": reachable, "models": models}}
    if _same_claude_account():
        workers["claude"]["same_account"] = True
    cooldowns = {key: {"until": datetime.fromtimestamp(value["until"]).strftime("%Y-%m-%d %H:%M"),
                       "minutes_left": round((value["until"] - time.time()) / 60, 1),
                       "reason": value.get("reason", "")} for key, value in _load_cooldowns().items()}
    result = {"version": BRIDGE_VERSION, "depth": CURRENT_DEPTH, "max_depth": MAX_DEPTH,
              "team": {agent: _team_models(agent, cfg) for agent in TEAM_DEFAULTS},
              "workers": workers, "cooldowns": cooldowns, "notes": _read_notes()}
    report = _budget_report()
    summary = {"levels": {name: dep["level"] for name, dep in report["departments"].items()}}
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
        workers["local"]["path"] = opencode
        result.update(ollama={"base_url": OLLAMA_API_ROOT},
                      allowed_modes=cfg.get("allowed_modes", DEFAULT_ALLOWED_MODES),
                      max_parallel=cfg.get("max_parallel", {"claude": 1, "codex": 2, "antigravity": 2}),
                      data_dir=str(_data_dir()))
    return _json_dumps(result)


@server.tool(structured_output=False)
async def bridge_budget(own_usage: str = "", refresh: bool = False) -> str:
    """Read every department's 5-hour and weekly limits; say how hard each may be leaned on.
    own_usage: the orchestrator's own usage as JSON text (a list of label/percentUsed/resetsAt).
    refresh: ignore the cache. Levels: spend, normal, unknown, save, blocked; 'order' is best first."""
    own = None
    if own_usage and own_usage.strip():
        try:
            if not isinstance(json.loads(own_usage), list):
                raise ValueError("expected a JSON list")
            own = budget.parse_own_usage(own_usage)
            if not own:
                raise ValueError("no usable entries (need label, percentUsed, resetsAt)")
        except ValueError as exc:
            return _json_dumps({"ok": False, "error": "INVALID_ARGUMENT", "detail": f"own_usage: {exc}"})
    state_path, history_path = _budget_paths()
    state = await asyncio.to_thread(budget.refresh, _budget_readers(), state_path, history_path,
                                    time.time(), force=bool(refresh))
    state = {name: entry for name, entry in state.items() if name in BUDGET_DEPARTMENTS}
    if not _claude_profile_dir():
        state.pop("claude", None)
    return json.dumps(_budget_report(state, own), ensure_ascii=False, separators=(",", ":"))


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
async def delegate_local_agent(
    prompt: str,
    cwd: str = "",
    model: str = "",
    mode: str = "fast",
    system: str = "",
    temperature: float = 0.2,
    max_tokens: int = 4096,
    think: bool | None = None,
    timeout_seconds: int = 300,
    prompt_file: str = "",
) -> str:
    """Run a local task: fast is text-only, workspace has read-only file tools,
    workspace-write can edit files and run shell commands in an explicit cwd.
    prompt_file appends UTF-8 text; workspace prompts must fit 24000 characters.
    """
    res = await _delegate("local", prompt, dict(
        cwd=cwd, model=model, mode=mode, system=system, temperature=temperature,
        max_tokens=max_tokens, think=think, timeout_seconds=timeout_seconds, prompt_file=prompt_file))
    return _json_dumps(res)


@server.tool(structured_output=False)
async def run_parallel_agents(
    tasks: list[dict[str, Any]],
    max_concurrency: int = 4,
    timeout_seconds: int = 360,
) -> str:
    """Run heterogeneous tasks concurrently; each task needs agent and prompt.
    Modes: codex read-only/workspace-write; claude read/edit/auto/manual/dontAsk;
    antigravity plan/accept-edits; local fast/workspace/workspace-write.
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


def _job_path(job_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", job_id):
        return None
    return _data_dir() / "jobs" / f"{job_id}.json"


def _save_job(job):
    try:
        _atomic_json(_job_path(job["job_id"]), job)
    except Exception as exc:
        _report_state_write(exc, "job")


def _finish_job(job_id, result, status=None):
    job = _JOBS[job_id]
    if job["status"] != "running":
        return
    job.update(status=status or ("done" if result["ok"] else "failed"),
               finished_at=time.time(), result=result)
    _save_job(job)


def _cancelled_job_result(prepared, started):
    return _finish(prepared, {"ok": False, "error": "CANCELLED"}, started, True)


@server.tool(structured_output=False)
async def start_agent_job(
    agent: str, prompt: str, cwd: str = "", model: str = "", mode: str = "",
    sandbox: str = "read-only", effort: str = "", timeout_seconds: int = 600,
    resume_session_id: str = "", prompt_file: str = "", team: bool = False,
) -> str:
    """Start a validated background task; poll check_agent_job or cancel_agent_job.
    Modes: codex read-only/workspace-write; claude read/edit/auto/manual/dontAsk;
    antigravity plan/accept-edits; local fast/workspace/workspace-write.
    """
    params = dict(cwd=cwd, model=model, mode=mode, effort=effort, timeout_seconds=timeout_seconds,
                  resume_session_id=resume_session_id, prompt_file=prompt_file, team=team)
    if agent.strip().lower() == "codex" and not mode:
        params["sandbox"] = sandbox
    started = time.monotonic()
    job_id = uuid.uuid4().hex[:10]
    try:
        prepared = _prepare(agent, prompt, params, delegation_id=job_id)
    except Exception as exc:
        prepared = {"id": job_id, "agent": agent, "model": model, "mode": mode, "prompt": prompt,
                    "ok": False, "error": "INTERNAL_ERROR", "detail": f"{type(exc).__name__}: {exc}"}
    if "error" in prepared:
        return _json_dumps(_finish(prepared, prepared, started, True))
    _JOBS[job_id] = {"job_id": job_id, "agent": prepared["agent"], "status": "running",
                     "started_at": time.time(), "finished_at": None, "server_pid": os.getpid(),
                     "prompt_chars": len(prepared["prompt"])}
    _save_job(_JOBS[job_id])
    async def runner():
        try:
            result = await _delegate(prepared["agent"], prepared["prompt"], prepared,
                                     delegation_id=job_id, job=True, wait_for_lock=True)
            _finish_job(job_id, result)
        except asyncio.CancelledError:
            result = _cancelled_job_result(prepared, started)
            _finish_job(job_id, result, "cancelled")
        except Exception as exc:
            result = _finish(prepared, {"ok": False, "error": "INTERNAL_ERROR",
                                       "detail": f"{type(exc).__name__}: {exc}"}, started, True)
            _finish_job(job_id, result, "failed")
        return result
    def done(task):
        if task.cancelled() and _JOBS[job_id]["status"] == "running":
            _finish_job(job_id, _cancelled_job_result(prepared, started), "cancelled")
    task = asyncio.create_task(runner())
    task.add_done_callback(done)
    _JOB_TASKS[job_id] = task
    return _json_dumps({"job_id": job_id, "status": "running"})


def _find_job(job_id):
    if job_id in _JOBS:
        return _JOBS[job_id]
    try:
        path = _job_path(job_id)
        return json.loads(_read_state(path)) if path else None
    except (OSError, ValueError):
        return None


def _job_summary(job, full=True):
    summary = {"job_id": job["job_id"], "agent": job.get("agent"), "status": job["status"],
               "elapsed_seconds": round(max(0, (job.get("finished_at") or time.time()) - job["started_at"]), 3)}
    if job["status"] == "running" and job.get("server_pid") != os.getpid():
        summary.update(status="lost", detail="the bridge restarted while this job was running; check the working directory for its changes")
    if job.get("result"):
        result = job["result"]
        summary["result"] = result if full else {"ok": result["ok"], "error": result.get("error"),
                                               "output_chars": len(result.get("output", ""))}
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
    return _json_dumps(_job_summary(job, full))


@server.tool(structured_output=False)
async def cancel_agent_job(job_id: str) -> str:
    """Cancel a background job and terminate its worker process tree."""
    job = _find_job(job_id)
    if job is None:
        return _json_dumps({"error": "UNKNOWN_JOB_ID", "job_id": job_id})
    task = _JOB_TASKS.get(job_id)
    if job["status"] == "running" and task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return _json_dumps(_job_summary(_find_job(job_id)))


@server.tool(structured_output=False)
async def list_agent_jobs() -> str:
    """List this bridge process's background jobs with status and elapsed seconds."""
    jobs = [{k: v for k, v in _job_summary(job, False).items() if k != "result"} for job in _JOBS.values()]
    return _json_dumps({"count": len(jobs), "jobs": jobs})


def main() -> None:
    _append_log({"t": _utc_now(), "type": "server_start", "version": BRIDGE_VERSION,
                 "pid": os.getpid(), "ppid": os.getppid(), "depth": CURRENT_DEPTH, "max_depth": MAX_DEPTH})
    server.run()


if __name__ == "__main__":
    main()
