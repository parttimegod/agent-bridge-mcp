"""Detect private material (credentials, credential paths) in text the caller gave.

Stdlib only. The bridge's own headers, rules and templates are never scanned: they name
these folders on purpose. Reasons returned here never echo a secret, only its kind.
"""
from __future__ import annotations

import codecs
import os
import re
from pathlib import Path

FILE_LIMIT = 256 * 1024
ENV_EXAMPLES = frozenset({"example", "sample", "template"})
SENSITIVE_HOME_DIRS = (".codex", ".gemini", ".ssh", ".aws")

PRIVATE_DATA_MESSAGE = ("Codex and Antigravity may not see credentials or credential paths "
                        "({reason}). Send this to claude (Claude Pro) or do it yourself.")

_SECRETS = (
    ("Anthropic API key", re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}")),
    ("API key (sk-)", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{32,}")),
    ("API key (sk-proj-)", re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{36}")),
    ("GitHub token", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{40,}")),
    ("AWS access key", re.compile(r"(?<![A-Za-z0-9])AKIA[A-Z0-9]{16}")),
    ("Google API key", re.compile(r"(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}")),
    ("Slack token", re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

# User names may contain spaces ("John Smith"), so they run to the next separator or line end.
_HOME = (r"(?:~|%USERPROFILE%|\$\{?HOME\}?|\$\{env:USERPROFILE\}|\$env:USERPROFILE"
         r"|[A-Za-z]:[\\/]+Users[\\/]+[^\\/\r\n\"'`<>|*?:]+"
         r"|/home/[^/\r\n\"'`]+|/Users/[^/\r\n\"'`]+)")
_SEP = r"[\\/]+"
_HOME_PATH = re.compile(
    _HOME + _SEP + r"(?:\.claude[\w.-]*|\.codex|\.gemini|\.ssh|\.aws|\.netrc|\.git-credentials)(?![\w-])(?!\.\w)",
    re.I)
_ENV_NAME = re.compile(r"(?<![\w.-])\.env((?:\.[\w-]+)*)(?![\w-])", re.I)
_FILE_NAMES = (
    ("PEM file", re.compile(r"(?<=[\w*])\.pem(?!\w)", re.I)),
    ("SSH key file", re.compile(r"(?<![\w-])id_(?:rsa|ed25519)[\w.-]*", re.I)),
    ("credentials file", re.compile(r"(?<![\w-])credentials[\w.-]*\.json(?!\w)", re.I)),
    ("OAuth credentials file", re.compile(r"(?<![\w-])oauth_creds\.json(?!\w)", re.I)),
)


def find_secret(text: str) -> str | None:
    """Secret-like string (token, PEM key) in text, or None. Used for file contents."""
    if text:
        for kind, pattern in _SECRETS:
            if pattern.search(text):
                return f"secret-like string ({kind})"
    return None


def find(text: str) -> str | None:
    """Kind of private material in a caller's own text, or None."""
    if not text:
        return None
    if reason := find_secret(text):
        return reason
    if _HOME_PATH.search(text):
        return "path into a home credential folder"
    for match in _ENV_NAME.finditer(text):
        if match.group(1).rsplit(".", 1)[-1].lower() not in ENV_EXAMPLES:
            return "a .env file"
    for kind, pattern in _FILE_NAMES:
        if pattern.search(text):
            return f"name of a {kind}"
    return None


def _is_env_file(name: str) -> bool:
    lower = name.lower()
    if lower == ".env":
        return True
    return (lower.startswith(".env.") and len(lower) > 5
            and lower.rsplit(".", 1)[-1] not in ENV_EXAMPLES)


def find_env_file(cwd: str) -> str | None:
    """A real .env or .env.<name> file at the top level of cwd."""
    if not cwd or not str(cwd).strip():
        return None
    try:
        with os.scandir(cwd) as entries:
            for entry in entries:
                if _is_env_file(entry.name) and entry.is_file():
                    return f"{entry.name} file in the working folder"
    except (OSError, ValueError):
        pass
    return None


def _in_sensitive_home(path: Path) -> bool:
    try:
        home = Path.home().resolve()
        resolved = path.resolve()
        if not resolved.is_relative_to(home):
            return False
        first = resolved.relative_to(home).parts[:1]
        return bool(first) and (first[0].lower().startswith(".claude")
                                or first[0].lower() in SENSITIVE_HOME_DIRS + (".netrc", ".git-credentials"))
    except (OSError, ValueError, RuntimeError):
        return False


def _decode(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # PowerShell `>` writes UTF-16 with a BOM
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8", errors="replace")


def _read_input(entry: str, cwd: str) -> str:
    try:
        path = Path(entry.strip())
        if not path.is_absolute():
            if not cwd:
                return ""  # no base folder: do not guess against the bridge's own folder
            path = Path(cwd) / path
        if _in_sensitive_home(path) or not path.is_file():
            return ""
        with path.open("rb") as handle:
            return _decode(handle.read(FILE_LIMIT))
    except (OSError, ValueError):
        return ""


def _list(value) -> list[str]:
    if not value:
        return []
    return [str(value)] if isinstance(value, str) else [str(v) for v in value]


def scan_task(task) -> str | None:
    """Reason a planned task needs private_data, or None. task: a Brief or a dict."""
    get = task.get if isinstance(task, dict) else (lambda name, default=None: getattr(task, name, default))
    cwd = str(get("cwd") or "")
    for name in ("goal", "inputs", "notes", "output", "done", "cwd", "owned_paths"):
        for text in _list(get(name)):
            if reason := find(text):
                return f"{name}: {reason}"
    for entry in _list(get("inputs")):
        # File contents get the secret-string rules only: a README may mention .env or ~/.ssh.
        if reason := find_secret(_read_input(entry, cwd)):
            return f"inputs file {Path(entry).name}: {reason}"
    if reason := find_env_file(cwd or os.getcwd()):  # omitted cwd means the server's own folder
        return f"cwd: {reason}"
    return None


def scan_direct(prompt: str, cwd: str = "", *, check_folder: bool = True) -> str | None:
    """Reason a direct Codex/Antigravity call carries private material, or None.

    prompt includes any prompt_file text but not the bridge's own headers.
    """
    if reason := find(prompt or ""):
        return f"prompt: {reason}"
    if reason := find(cwd or ""):
        return f"cwd: {reason}"
    if check_folder and (reason := find_env_file(cwd or os.getcwd())):
        return f"cwd: {reason}"
    return None


def refusal(reason: str) -> str:
    return PRIVATE_DATA_MESSAGE.format(reason=reason)
