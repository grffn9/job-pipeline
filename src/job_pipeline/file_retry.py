"""Windows' brief refusal of a file being opened or replaced, waited out.

On Windows a file another thread or process has open can't be replaced with `os.replace`, and
a file being replaced can't be opened, for a moment: both raise PermissionError. Every writer
that replaces a file the ui reads, and the ui's reads of those files, go through `retrying`, so
that moment passes instead of failing the save or the read. POSIX never refuses either, so on
Linux and macOS the first try is the one that counts.

This module imports nothing of the package's own, so any module can use it without a cycle.
"""

from __future__ import annotations

import time
from collections.abc import Callable

# Half a second, as boards' own retry gave (onboarding's waited five): the other side only
# holds one of these files open to read or replace a few kilobytes, which takes milliseconds,
# so half a second outlasts any refusal from that. A refusal that lasts longer isn't that race
# (a workbook open in Excel, a file that really isn't writable), and it surfaces in half a
# second rather than holding a ui request for five.
WAIT = 0.5  # seconds a refused step is tried again for, in all
POLL = 0.02  # seconds between tries


def retrying[T](step: Callable[[], T]) -> T:
    """step's result, tried again for up to WAIT seconds while it raises PermissionError.
    The last refusal is raised. step must be safe to run again after a refusal: an open, a
    read or an os.replace, which do nothing when they are refused."""
    deadline = time.monotonic() + WAIT
    while True:
        try:
            return step()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(POLL)
