"""Git worktrees for isolated writers and snapshots of uncommitted changes."""

import os
import shutil
import stat
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Lock


DEFAULT_GITIGNORE: str = """\
.venv/
venv/
node_modules/
__pycache__/
.pytest_cache/
*.pyc
.env
.env.*
*.log
logs/
data/
dist/
build/
.serena/
Library/
Temp/
obj/
"""
MAX_INIT_FILES = 5000
MAX_INIT_BYTES = 200 * 1024 * 1024
_SNAPSHOT_LOCK = Lock()


def _force_remove(function, path, _info) -> None:
    # Git marks object files read-only on Windows; rmtree needs write access to delete them.
    os.chmod(path, stat.S_IWRITE)
    function(path)


def sweep_worktrees_root(root: Path) -> list[Path]:
    """Remove empty folders between root and the worktrees (never root, never inside a worktree).

    Returns orphaned worktrees: folders whose .git file names a gitdir that does not exist.
    """
    orphans: list[Path] = []
    if not root.is_dir():
        return orphans
    between: list[Path] = []
    for current, dirs, _files in os.walk(root):
        folder = Path(current)
        marker = folder / ".git"
        if marker.exists():
            dirs[:] = []  # a worktree: never look inside
            if marker.is_file():
                try:
                    text = marker.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if text.startswith("gitdir:") and not (folder / text[7:].strip()).exists():
                    orphans.append(folder)
            continue
        if folder != root:
            between.append(folder)
    for folder in reversed(between):
        try:
            folder.rmdir()  # fails on a non-empty folder
        except OSError:
            pass
    return orphans


class RepoTooLarge(Exception):
    """The initial commit would exceed the file or byte limit."""


def git(args: list[str], cwd: Path, *, env: dict | None = None, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=cwd,
        env={**os.environ, **env} if env is not None else None,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    result.stdout = result.stdout.decode("utf-8", errors="surrogateescape")
    result.stderr = result.stderr.decode("utf-8", errors="surrogateescape")
    if check:
        result.check_returncode()
    return result.stdout


def repo_root(path: Path) -> Path | None:
    root = git(["rev-parse", "--show-toplevel"], path, check=False).rstrip("\n")
    return Path(root).resolve() if root else None


def _identity_options(root: Path) -> list[str]:
    options = []
    for key, fallback in (
        ("user.name", "agent-bridge"),
        ("user.email", "agent-bridge@localhost"),
    ):
        if not git(["config", "--get", key], root, check=False).strip():
            options.extend(["-c", f"{key}={fallback}"])
    return options


def _check_initial_size(root: Path) -> None:
    # With an empty index these are the paths add -A --dry-run would add.
    # NUL delimiters keep Git's path quoting and embedded newlines out of the count.
    paths = git(["ls-files", "--others", "--exclude-standard", "-z"], root)
    count = paths.count("\0")
    if count > MAX_INIT_FILES:
        raise RepoTooLarge(f"REPO_TOO_LARGE: {count} files exceeds {MAX_INIT_FILES} in {root}")

    size = 0
    for name in paths.split("\0")[:-1]:
        # An embedded repository is one gitlink. Its contents are outside the commit.
        if not name.endswith("/"):
            size += (root / name).lstat().st_size
        if size > MAX_INIT_BYTES:
            raise RepoTooLarge(f"REPO_TOO_LARGE: more than {MAX_INIT_BYTES} bytes in {root}")


def ensure_repo(path: Path) -> dict:
    root = repo_root(path)
    if root is not None:
        return {"root": root, "created": False, "gitignore_written": False, "initial_commit": None}

    root = path.resolve()
    git_dir = root / ".git"
    ignore = root / ".gitignore"
    ignore_written = False
    git_dir.mkdir()
    try:
        git(["init", "--quiet"], root)
        try:
            with ignore.open("xb") as stream:
                ignore_written = True
                stream.write(DEFAULT_GITIGNORE.encode("utf-8"))
        except FileExistsError:
            pass
        _check_initial_size(root)
        git(["add", "-A"], root)
        git([*_identity_options(root), "commit", "--allow-empty", "-m",
             "agent-bridge: initial commit"], root)
        head = git(["rev-parse", "HEAD"], root).strip()
    except Exception:
        shutil.rmtree(git_dir, onerror=_force_remove)
        if ignore_written:
            ignore.unlink()
        raise
    return {"root": root, "created": True, "gitignore_written": ignore_written,
            "initial_commit": head}


def base_for_worktrees(root: Path) -> dict:
    head = git(["rev-parse", "HEAD"], root).strip()
    status = git(["--no-optional-locks", "status", "--porcelain=v1", "-z",
                  "--untracked-files=normal"], root)
    if not status:
        return {"base": head, "dirty": False}

    git_dir = Path(git(["rev-parse", "--absolute-git-dir"], root).rstrip("\n"))
    index = git_dir / f"agent-bridge-index-{os.getpid()}"
    env = {"GIT_INDEX_FILE": str(index)}
    with _SNAPSHOT_LOCK:
        try:
            git(["read-tree", head], root, env=env)
            git(["add", "-A"], root, env=env)
            tree = git(["write-tree"], root, env=env).strip()
            snapshot = git([*_identity_options(root), "commit-tree", tree, "-p", head,
                            "-m", "agent-bridge: snapshot of uncommitted work"],
                           root, env=env).strip()
        finally:
            index.unlink(missing_ok=True)
    return {"base": snapshot, "dirty": True}


def add_worktree(root: Path, base: str, branch: str, parent: Path) -> Path:
    git(["check-ref-format", f"refs/heads/{branch}"], root)
    worktree = parent.resolve() / branch
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git(["worktree", "add", "-b", branch, "--", str(worktree), base], root)
    return worktree


def commit_all(worktree: Path, message: str) -> str | None:
    git(["add", "-A"], worktree)
    if not git(["diff", "--cached", "--name-only", "-z", "--"], worktree):
        return None
    git([*_identity_options(worktree), "commit", "-m", message], worktree)
    return git(["rev-parse", "HEAD"], worktree).strip()


def changed_files(root: Path, base: str, ref: str) -> list[str]:
    names = git(["diff", "--name-only", "--no-renames", "-z", base, ref, "--"], root)
    return names.split("\0")[:-1]


def diff_stat(root: Path, base: str, ref: str) -> str:
    return git(["diff", "--stat", "--no-color", base, ref, "--"], root)


def patch(root: Path, base: str, ref: str) -> str:
    return git(["diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
                "--src-prefix=a/", "--dst-prefix=b/", base, ref, "--"], root)


def outside_owned(changed: list[str], owned: list[str]) -> list[str]:
    patterns = [path.replace("\\", "/").removeprefix("./").rstrip("/") for path in owned]
    return [
        path for path in changed
        if not any(path == pattern or path.startswith(pattern + "/")
                   or fnmatchcase(path, pattern) for pattern in patterns)
    ]


def remove_worktree(root: Path, worktree: Path, *, delete_branch: bool = False) -> None:
    worktree = worktree.resolve()
    branch = ""
    if delete_branch:
        branch = git(["symbolic-ref", "--quiet", "HEAD"], worktree, check=False).strip()
    git(["worktree", "remove", "--", str(worktree)], root)
    if branch.startswith("refs/heads/"):
        git(["branch", "-D", "--", branch.removeprefix("refs/heads/")], root)
