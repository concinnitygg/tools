import errno
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cn import gpu_lock, verdict

# Holds the lock on the file it is given until it is killed.
HOLDER = """
import sys, time
file = open(sys.argv[1], "rb")
if sys.platform == "win32":
    import msvcrt
    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(file, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(60)
"""


class GpuLockTests(unittest.TestCase):
    def test_the_lock_is_seen_while_its_process_lives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gpu.lock"
            self.assertFalse(gpu_lock.is_held(path), "no file yet")
            path.touch()
            self.assertFalse(gpu_lock.is_held(path), "a file alone holds nothing")
            with subprocess.Popen([sys.executable, "-c", HOLDER, str(path)], stdout=subprocess.PIPE) as holder:
                try:
                    holder.stdout.readline()
                    with mock.patch.object(gpu_lock, "lock_path", return_value=path):
                        with self.assertRaises(verdict.AlreadyRunning):
                            gpu_lock.require_free()
                finally:
                    holder.kill()
                    holder.wait()
            self.assertFalse(gpu_lock.is_held(path), "it went with the process")

    def test_only_a_refused_lock_counts_as_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gpu.lock"
            path.touch()
            with mock.patch.object(gpu_lock, "_try_lock", side_effect=OSError(gpu_lock.HELD, "held")):
                self.assertTrue(gpu_lock.is_held(path))
            with mock.patch.object(gpu_lock, "_try_lock", side_effect=OSError(errno.EIO, "broken")):
                with self.assertRaises(OSError) as failed:
                    gpu_lock.is_held(path)
            self.assertEqual(failed.exception.errno, errno.EIO)

    def test_the_base_is_the_platforms_per_user_folder(self):
        cases = [
            ("Darwin", {"HOME": "/u"}, Path("/u/Library/Application Support")),
            ("Linux", {"HOME": "/u"}, Path("/u/.local/share")),
            ("Linux", {"HOME": "/u", "XDG_DATA_HOME": "/data"}, Path("/data")),
            ("Windows", {"LOCALAPPDATA": "/local", "APPDATA": "/roaming"}, Path("/local")),
            ("Windows", {"APPDATA": "/roaming"}, Path("/roaming")),
            ("Linux", {}, None),
        ]
        for system, env, expected in cases:
            self.assertEqual(gpu_lock.per_user_base(system, env), expected, (system, env))
