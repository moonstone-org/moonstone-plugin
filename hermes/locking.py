"""Cross-process locks for files replaced atomically by the dashboard and gateway."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import time


@contextmanager
def locked(file):
    # Keep the same sidecar across replacements and across plugin versions.
    path = Path(str(file) + ".lock")
    flags = os.O_CREAT | os.O_RDWR
    if os.name == "nt":
        if path.is_symlink():
            raise OSError(errno.ELOOP, "Lock file cannot be a symlink", str(path))
    else:
        flags |= os.O_NOFOLLOW

    fd = os.open(path, flags, 0o600)
    try:
        if os.name != "nt":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
            return

        import msvcrt
        # Lock byte zero, even on an empty file. LK_LOCK gives up after ten attempts.
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as error:
                if error.errno != errno.EACCES:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)
