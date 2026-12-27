"""How to start this same flograph again.

flograph is started in more than one way, and they are not interchangeable: a
one-file bundle is a path to a .py that carries its own source, an installed
one is `-m flograph` and has no path to point at, and a checkout that isn't
installed is its main.py. Each runs under one particular interpreter, the
environment that has PySide6 and pandas in it, so what is worked out here
always names that one and never leaves it to whatever `python` means.

There are two questions. What a desktop shortcut (`resolve_launch`) or the
Windows task of a schedule (`run_launch`) should start is asked now and answered
in a month, by a desktop that knows nothing of this process. What a run is
carried out by (`run_command`) is started from this process, and lives no longer
than it does.

Qt-free: a scheduled run looks after the real one from a process that is to
stay small.
"""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import flograph

# Windows only: keep the probe's console window from flashing up.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: Starts this flograph, whose folder comes first, and not another one that
#: Python may have installed. The folder is taken off the path again: it can be
#: site-packages, and what lies there must not come before Python's own modules.
#: Those that flograph itself begins with are there before it.
SAME_FLOGRAPH = (
    "import os, sys, typing; sys.path.insert(0, sys.argv.pop(1)); "
    "import flograph; del sys.path[0]; from flograph.__main__ import main; "
    "sys.exit(main())")


@dataclass(frozen=True)
class Launch:
    """The command a shortcut or a schedule should run, and why it looks like
    that."""

    argv: list[str]
    workdir: str | None
    kind: str          # "onefile" | "module" | "source"
    note: str          # one line for the dialog


def python_exe() -> str:
    """The interpreter to launch with — pythonw.exe where it exists, so a
    Windows shortcut doesn't drag a console window along behind the app."""
    return _beside("pythonw.exe")


def _beside(name: str) -> str:
    """The program `name` of the environment this process runs in. Only
    Windows has two of them; elsewhere it is always the one that runs."""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.with_name(name).exists():
        return str(exe.with_name(name))
    return str(exe)


def onefile_path(main_module=None) -> str | None:
    """The path of the running single-file bundle, or None.

    The bundle unpacks itself to a temp dir that is deleted at exit, so the
    only durable thing to point a shortcut at is the .py the user was handed
    — which is `__main__` itself, identified by the base64 blob it carries.
    """
    module = main_module if main_module is not None else sys.modules.get("__main__")
    if module is None or not hasattr(module, "_BUNDLE_B64"):
        return None
    path = getattr(module, "__file__", None)
    return str(Path(path).resolve()) if path else None


def module_importable(python: str | None = None) -> bool:
    """Whether a *fresh* interpreter finds this flograph on its own.

    This one, and not merely one: a checkout may be running beside an installed
    flograph of another version, and a shortcut is to open the one in use.

    PYTHONPATH is dropped for the probe: the shortcut will be double-clicked
    from a desktop that has no idea what this process's environment was, so
    anything that only works because of it is a false yes. So is a folder that
    happens to be the current one, hence -P.
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    try:
        proc = subprocess.run(
            [python or sys.executable, "-P", "-c",
             "import importlib.util, os, sys;"
             "found = importlib.util.find_spec('flograph');"
             "sys.exit(not (found and found.origin"
             " and os.path.samefile(found.origin, sys.argv[1])))",
             flograph.__file__],
            env=env, timeout=30, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def source_launcher() -> str | None:
    """`<repo>/main.py` when running from an uninstalled checkout."""
    launcher = Path(__file__).resolve().parents[2] / "main.py"
    return str(launcher) if launcher.exists() else None


def resolve_launch(project: str | None = None, *, main_module=None,
                   probe=None) -> Launch:
    """Work out how this flograph was started, and how to start it again.

    -P, because without it a random.py or an email.py lying in the working
    folder would run in place of Python's own, and flograph would not open.
    """
    python = [python_exe(), "-P"]
    importable = probe if probe is not None else module_importable

    bundle = onefile_path(main_module)
    if bundle:
        argv, workdir, kind = [*python, bundle], str(Path(bundle).parent), "onefile"
        note = f"Runs the one-file bundle {Path(bundle).name} with this environment's Python."
    elif importable(sys.executable):
        argv, workdir, kind = [*python, "-m", "flograph"], None, "module"
        note = "Runs the installed flograph package with this environment's Python."
    elif (launcher := source_launcher()):
        argv, workdir, kind = [*python, launcher], str(Path(launcher).parent), "source"
        note = ("This flograph isn't installed in this environment, so the "
                f"checkout's {Path(launcher).name} is run directly.")
    else:
        argv, workdir, kind = [*python, "-m", "flograph"], None, "module"
        note = ("Couldn't confirm flograph is importable — the shortcut still "
                "runs `-m flograph`, so check it opens before relying on it.")

    if project:
        argv = [*argv, str(project)]
        workdir = str(Path(project).parent)
    return Launch(argv=argv, workdir=workdir, kind=kind, note=note)


def run_launch(schedule_file: str | os.PathLike, *, main_module=None,
               probe=None) -> Launch:
    """What Windows, or cron, starts when a schedule is due.

    It starts in the program's folder and not in the flow's: with one that has
    been moved or deleted Windows starts nothing at all, and flograph couldn't
    say so. Hence the whole path of the schedule as well.
    """
    launch = resolve_launch(main_module=main_module, probe=probe)
    return Launch(
        argv=[*launch.argv, "run", "--schedule",
              os.path.abspath(schedule_file)],
        workdir=str(Path(launch.argv[0]).parent), kind=launch.kind,
        note=launch.note)


def run_command(*args: str) -> list[str]:
    """`flograph <args>` as a command for a process of its own, to be started
    from this one: the same code, wherever this process got it from.

    Not under pythonw.exe, even when this process is. A step that starts a
    console program (Shell Command, say) would put a black window on the
    screen each time, because there is none for it to share. Start it with
    `creationflags=CREATE_NO_WINDOW` and they share one nobody sees.
    """
    return [_beside("python.exe"), "-P", "-c", SAME_FLOGRAPH,
            str(Path(flograph.__file__).resolve().parent.parent), *args]


def display_command(launch: Launch) -> str:
    """The command as the user would have to type it."""
    if sys.platform == "win32":
        return subprocess.list2cmdline(launch.argv)
    import shlex
    return shlex.join(launch.argv)
