"""Whether a Concinnity session or benchmark holds this machine's GPU.

The engine holds an operating system lock on one file while it has a session
open or runs a benchmark, and the lock goes when its process does. A server with
no session open holds nothing.
"""

import errno
import os
import platform
from pathlib import Path

from . import verdict

if platform.system() == "Windows":
    import msvcrt

    # What locking a file another process holds fails with.
    HELD = errno.EACCES

    def _try_lock(file):
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    HELD = errno.EWOULDBLOCK

    def _try_lock(file):
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def per_user_base(system=None, env=None):
    """The folder the engine keeps its per-user state under; `None` when the
    environment names none."""
    system = system or platform.system()
    env = os.environ if env is None else env
    home = env.get("HOME")
    if system == "Windows":
        base = env.get("LOCALAPPDATA") or env.get("APPDATA")
        return Path(base) if base else None
    if system == "Darwin":
        return Path(home) / "Library" / "Application Support" if home else None
    if env.get("XDG_DATA_HOME"):
        return Path(env["XDG_DATA_HOME"])
    return Path(home) / ".local" / "share" if home else None


def lock_path():
    base = per_user_base()
    return base / "concinnity" / "gpu.lock" if base else None


def is_held(path):
    """Whether a process holds the lock at `path`. Nothing is left locked. Raises
    when that cannot be told."""
    try:
        with open(path, "rb") as file:
            try:
                _try_lock(file)
            except OSError as e:
                if e.errno != HELD:
                    raise
                return True
    except FileNotFoundError:
        pass
    return False


def require_free():
    """Refuse to start while a session or a benchmark holds the GPU."""
    path = lock_path()
    if path is not None and is_held(path):
        raise verdict.AlreadyRunning("a Concinnity session or benchmark holds the GPU; close it first")
