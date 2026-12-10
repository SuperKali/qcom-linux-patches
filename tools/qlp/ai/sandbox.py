"""Read-only shell for the AI: as QLP_AI_USER without network or secrets in CI, as the caller locally."""

from __future__ import annotations

import os
import pwd
import shutil
import signal
import subprocess
from pathlib import Path

MAX_OUTPUT = 24000       # characters returned to the model, head and tail kept
TIMEOUT_S = 180
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": "/nonexistent",
       "PAGER": "cat", "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1", "TERM": "dumb",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}


def ai_user() -> str | None:
    return os.environ.get("QLP_AI_USER") or None


def isolated() -> bool:
    return bool(ai_user())


def available() -> bool:
    """In CI only as QLP_AI_USER, the runner user can read the API key from /proc."""
    return isolated() or not os.environ.get("CI")


def _argv(cmd: str, timeout: int) -> list[str]:
    inner = ["timeout", "-k", "5", str(timeout), "env", "-i", *(f"{k}={v}" for k, v in ENV.items()), "bash", "--noprofile", "--norc", "-c", cmd]
    user = ai_user()
    if not user:
        return inner
    setpriv = shutil.which("setpriv") or "setpriv"
    pw = pwd.getpwnam(user)
    return ["sudo", "-n", "unshare", "--net", "--", setpriv, f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--clear-groups",
            "--no-new-privs", "--", *inner]


def clip(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 3 // 4], text[-limit // 5:]
    return f"{head}\n... {len(text) - len(head) - len(tail)} characters cut, narrow the command ...\n{tail}"


def run(cmd: str, cwd: Path, timeout: int = TIMEOUT_S) -> str:
    """Run one command in cwd, never raises."""
    cmd = (cmd or "").strip()
    if not available():
        return "the shell is off: no QLP_AI_USER on this runner"
    if not cmd:
        return "empty command"
    try:
        p = subprocess.Popen(_argv(cmd, timeout), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return f"could not start the command: {e}"
    try:
        out, _ = p.communicate(timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out, _ = p.communicate()
        return clip(out.decode(errors="replace")) + f"\n[killed after {timeout} s, narrow the command]"
    text = out.decode(errors="replace")
    if p.returncode in (124, 137):
        return clip(text) + f"\n[stopped after {timeout} s, narrow the command]"
    return clip(text) + (f"\n[exit {p.returncode}]" if p.returncode else "") if text else f"[no output, exit {p.returncode}]"
