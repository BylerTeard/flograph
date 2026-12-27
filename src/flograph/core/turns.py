"""Steps that write to one file take turns.

Branches of a flow run at the same time, and several may end in a step that
adds to the same file. Each looks at what is there and writes the rest, so
two at once write over each other's rows, or save a workbook without the
other's sheet, and both say that all went well.
"""
from __future__ import annotations

import errno
import hashlib
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import IO, Iterator, Optional

_files: dict[str, threading.Lock] = {}


@contextmanager
def alone_with(path: "str | os.PathLike", ctx) -> Iterator[None]:
    """No other step has its turn with this file meanwhile. Whoever waits for
    one can still be stopped."""
    name = os.path.normcase(os.path.realpath(path))
    # Windows leaves this on where another step makes the file just now
    name = name.replace("\\\\?\\unc\\", "\\\\").removeprefix("\\\\?\\")
    turn = _files.setdefault(name, threading.Lock())
    while not turn.acquire(timeout=0.1):
        ctx.check_cancelled()
    try:
        yield
    finally:
        turn.release()


@contextmanager
def alone_on_this_pc(path: "str | os.PathLike", ctx) -> Iterator[None]:
    """No other flograph either, such as a run on a schedule beside the window.
    Goes inside `alone_with`, and for a moment only: who waits is not told
    what for."""
    name = os.path.normcase(os.path.realpath(path))
    folder = os.path.join(tempfile.gettempdir(), "flograph-turns")
    lock = os.path.join(folder, hashlib.sha1(
        name.encode("utf-8", "surrogatepass")).hexdigest()[:16])
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    free, file = claim(lock)
    while free is False:
        ctx.check_cancelled()
        time.sleep(0.05)
        free, file = claim(lock)
    try:
        yield
    finally:
        if file is not None:
            file.close()


def claim(path: str) -> "tuple[Optional[bool], Optional[IO]]":
    """`(whether nobody else has this file, what says that we do)`: a lock,
    which the system lets go of however this process ends, or when what comes
    back is closed. None where there can be no lock."""
    try:
        file = open(path, "ab")
    except OSError:
        return None, None
    try:
        if sys.platform == "win32":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        file.close()
        taken = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        return (False if taken else None), None
    return True, file
