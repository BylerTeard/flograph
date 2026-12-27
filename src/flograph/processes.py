"""Ending a program together with whatever it started."""
from __future__ import annotations

import subprocess
import sys
from typing import Any, Callable


def end_process_tree(pid: int) -> None:
    """Kill process `pid` and everything running beneath it.

    Killing a process does not reach its children on any platform: pip's
    builds, for one, run in processes of their own and outlive it. The parent
    goes first, so it cannot start another while its children are ended.
    Returns without waiting for them to finish exiting.
    """
    import psutil

    try:
        root = psutil.Process(pid)
        tree = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    for member in tree:
        try:
            member.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def start_tied(command: list[str], **options: Any
               ) -> tuple[subprocess.Popen, Callable[[], None]]:
    """`subprocess.Popen` of a program that is to end when this one does, and
    all that it starts with it, however that comes about. Also comes back:
    what unties them.

    "End" in Windows Task Scheduler ends the one program that the task named.
    What that has started goes on, with nobody left to look after it. Windows
    does have a way to tie them together, a job, which is gone with the last
    one that holds it, and all in it with that. Elsewhere, where a process is
    asked to end and can see to it itself, this is `Popen` and no more.

    Not this process itself: a venv's python.exe is in a job of its own, which
    everything in ours would then belong to as well, and could never leave.
    """
    if sys.platform != "win32":
        return subprocess.Popen(command, **options), lambda: None
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):     # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
                    ("sizes", ctypes.c_size_t * 2), ("most", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t),
                    ("classes", wintypes.DWORD * 2),
                    ("counted", ctypes.c_uint64 * 6),
                    ("memory", ctypes.c_size_t * 4)]

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    # the handle is let go of by the system, when this process ends
    job = wintypes.HANDLE(kernel32.CreateJobObjectW(None, None))

    def limit(flags: int) -> None:
        kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(Limits(flags=flags)), ctypes.sizeof(Limits))

    limit(0x2000)               # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # What it had started before it was tied would be free of us, and a venv's
    # python.exe starts the real one at once. So it is held until it is tied.
    held = options.pop("creationflags", 0) | 0x4        # CREATE_SUSPENDED
    process = subprocess.Popen(command, creationflags=held, **options)
    handle = wintypes.HANDLE(int(process._handle))
    kernel32.AssignProcessToJobObject(job, handle)
    if ctypes.WinDLL("ntdll").NtResumeProcess(handle):
        process.kill()
        process.wait()
        raise OSError("Windows did not let it begin")
    return process, lambda: limit(0)
