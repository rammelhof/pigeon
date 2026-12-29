"""Tiny filesystem helpers shared by the persistence writers."""

import os
import time


def replace_atomic(tmp, path, attempts=6):
    """os.replace(tmp, path) with retries for Windows ERROR_ACCESS_DENIED.

    On Windows, replacing a file that another handle has open fails with
    WinError 5 unless every handle used FILE_SHARE_DELETE — and the
    lock-free readers (state_read from the heartbeat/scheduler threads,
    the test sections) open the state files without sharing-delete. The
    writer therefore retries briefly until the reader closes; on POSIX
    os.replace never fails this way (winerror is absent -> raise at once).
    """
    for i in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except OSError as e:
            if getattr(e, "winerror", None) != 5 or i == attempts - 1:
                raise
            time.sleep(0.02 * (i + 1))
