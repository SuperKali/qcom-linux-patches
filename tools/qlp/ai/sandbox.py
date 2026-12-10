"""Read-only shell for the AI: as QLP_AI_USER without network or secrets, or as the caller with QLP_AI_UNSAFE_SHELL=1."""

from __future__ import annotations

import collections
import os
import pwd
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

MAX_OUTPUT = 24000       # characters returned to the model, head and tail kept
MAX_READ = 64 << 20      # bytes read from one command before it is killed
TIMEOUT_S = 180
CHUNK = 65536
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": "/nonexistent",
       "PAGER": "cat", "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1", "TERM": "dumb",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}


def ai_user() -> str | None:
    return os.environ.get("QLP_AI_USER") or None


def isolated() -> bool:
    return bool(ai_user())


def available() -> bool:
    """As the caller the shell can read the API key from /proc, so it needs an explicit opt-in."""
    return isolated() or os.environ.get("QLP_AI_UNSAFE_SHELL") == "1"


def _argv(cmd: str, timeout: int) -> list[str]:
    inner = ["env", "-i", *(f"{k}={v}" for k, v in ENV.items()), "timeout", "-k", "5", str(timeout),
             "bash", "--noprofile", "--norc", "-c", cmd]
    user = ai_user()
    if not user:
        return inner
    setpriv = shutil.which("setpriv") or "setpriv"
    pw = pwd.getpwnam(user)
    # new pid namespace: every process of the command dies with it, also one that called setsid
    return ["sudo", "-n", "unshare", "--net", "--pid", "--fork", "--kill-child", "--", setpriv, f"--reuid={pw.pw_uid}",
            f"--regid={pw.pw_gid}", "--clear-groups", "--no-new-privs", "--", *inner]


def clip(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    head, tail = text[: limit * 3 // 4], text[-limit // 5:]
    return f"{head}\n... {len(text) - len(head) - len(tail)} characters cut, narrow the command ...\n{tail}"


class _Reader(threading.Thread):
    """Keeps the head and tail of a pipe, counts the rest."""

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe, self.head, self.tail, self.tail_size, self.total = pipe, bytearray(), collections.deque(), 0, 0

    def run(self) -> None:
        try:
            while chunk := self.pipe.read1(CHUNK):
                self.total += len(chunk)
                room = MAX_OUTPUT * 3 - len(self.head)
                if room > 0:
                    self.head += chunk[:room]
                    chunk = chunk[room:]
                if chunk:
                    self.tail.append(chunk)
                    self.tail_size += len(chunk)
                    while len(self.tail) > 1 and self.tail_size - len(self.tail[0]) >= MAX_OUTPUT:
                        self.tail_size -= len(self.tail.popleft())
                if self.total > MAX_READ:
                    return
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        tail = b"".join(self.tail)
        cut = self.total - len(self.head) - len(tail)
        body = self.head.decode(errors="replace") + (f"\n... {cut} bytes not read ...\n" if cut > 0 else "")
        return clip(body + tail.decode(errors="replace"))


def _kill(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass


def run(cmd: str, cwd: Path, timeout: int = TIMEOUT_S) -> str:
    """Run one command in cwd, never raises."""
    cmd = (cmd or "").strip()
    if not available():
        return "the shell is off: no QLP_AI_USER, and QLP_AI_UNSAFE_SHELL is not set"
    if not cmd:
        return "empty command"
    try:
        p = subprocess.Popen(_argv(cmd, timeout), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return f"could not start the command: {e}"
    reader = _Reader(p.stdout)
    reader.start()
    end = time.monotonic() + timeout + 30
    while p.poll() is None and reader.total <= MAX_READ and time.monotonic() < end:
        time.sleep(0.05)
    note = ""
    if reader.total > MAX_READ:
        note = f"\n[killed after {MAX_READ >> 20} MB of output, narrow the command]"
    elif p.poll() is None:
        note = f"\n[killed after {timeout} s, narrow the command]"
    if note:
        _kill(p)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _kill(p)
    reader.join(timeout=5)  # a detached child holding the pipe does not hold the answer
    text = reader.text()
    if note:
        return text + note
    if p.returncode in (124, 137):
        return text + f"\n[stopped after {timeout} s, narrow the command]"
    return text + (f"\n[exit {p.returncode}]" if p.returncode else "") if text else f"[no output, exit {p.returncode}]"
