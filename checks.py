"""Run a brief's acceptance command in its working directory."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
from tempfile import TemporaryFile
import time


@dataclass
class CheckResult:
    passed: bool
    exit_code: int | None
    timed_out: bool
    seconds: float
    output_tail: str


def shell_command(command: str) -> list[str]:
    if os.name == "nt":
        shell = shutil.which("pwsh") or "powershell"
        return [shell, "-NoProfile", "-NonInteractive", "-Command", command]
    return ["/bin/sh", "-c", command]


@contextmanager
def _windows_job(process: subprocess.Popen):
    if os.name != "nt":
        yield None
        return

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel.CreateJobObjectW(None, None)
    try:
        # Popen already holds the process handle with the required access.
        if handle and kernel.AssignProcessToJobObject(handle, int(process._handle)):
            yield kernel, handle
        else:
            yield None
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _kill_tree(process: subprocess.Popen, job) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            if job is None:
                raise
        if job is not None:
            kernel, handle = job
            if not kernel.TerminateJobObject(handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_done(
    command: str,
    cwd: Path,
    timeout_seconds: int = 900,
    env: dict | None = None,
    tail_chars: int = 4000,
) -> CheckResult:
    started = time.monotonic()
    timed_out = False
    windows = os.name == "nt"
    # File-backed capture keeps large output off the heap and avoids waiting for
    # inherited output handles to close after the shell exits.
    with TemporaryFile() as output:
        process = subprocess.Popen(
            shell_command(command),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
            start_new_session=not windows,
        )
        with _windows_job(process) as job:
            try:
                exit_code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = None
                try:
                    _kill_tree(process, job)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()

        output_tail = ""
        if tail_chars > 0:
            end = output.seek(0, os.SEEK_END)
            # Every UTF-8 character occupies at most four bytes.
            start = output.seek(max(0, end - 4 * tail_chars))
            output_tail = output.read(end - start).decode("utf-8", errors="replace")[-tail_chars:]

    return CheckResult(exit_code == 0, exit_code, timed_out, time.monotonic() - started, output_tail)
