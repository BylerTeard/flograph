"""The tasks in Windows Task Scheduler that start flograph's schedules.

What a schedule says is in `flograph.schedules`. Here it is put into Windows,
and Windows is asked how it stands: `tasks`, `put`, `pause`, `run_now`, `stop`
and `remove`. Each of them waits for Windows, so the window goes through `ask`,
which does it on a thread and hands back the answer.

It speaks to the service itself (COM, by way of Qt's QAxObject), which gives
dates as dates, results as numbers and refusals with their reason. Three things
to know about that way:

- A call that fails returns None, and the reason comes by a signal. Every
  object is listened to (`_Com`), and what went wrong is raised as `Refused`.
- A call of the wrong shape can do nothing, or something else, and say nothing.
  `dynamicCall` needs its arguments in a list: a single text would be taken for
  a list of its letters. `querySubObject` needs them one by one: a list would
  arrive as the first of them, and [1] as 0. So whatever is written is read back
  and compared, and nobody is told "scheduled" because a call returned.
- Its objects belong to the thread that made them, and have to be gone before
  the thread lets go of COM.

With FLOGRAPH_SCHEDULER=off in the environment every one of them refuses, and
nothing reaches Windows. The tests run like that.
"""
from __future__ import annotations

import ctypes
import itertools
import os
import re
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from queue import SimpleQueue
from typing import Any, Callable, Iterator, Optional

import shiboken6
from PySide6.QtCore import QObject, Qt, Signal

from flograph import schedules
from flograph.launch import Launch
from flograph.schedules import Schedule

try:        # only Windows has it
    from PySide6.QtAxContainer import QAxObject
except ImportError:
    QAxObject = None

_CREATE_OR_UPDATE, _SIGNED_IN_ONLY, _HIDDEN_TOO = 6, 3, 1
_RUNNING = 4
_NOT_THERE = (0x80070002, 0x80070003)
_NAME = re.compile(r".* ([0-9a-f]{8})")


class Refused(Exception):
    """Windows would not, or was not asked. The text is for the user. `left`:
    it has something else now than before all the same."""

    def __init__(self, words: str, code: int = 0, left: bool = False) -> None:
        super().__init__(words)
        self.code, self.left = code, left


@dataclass(frozen=True)
class Task:
    """One task of flograph's, as Windows has it."""

    id: str                         # the schedule's
    name: str                       # the full one, \flograph\Sales 3f2a91bc
    enabled: bool
    running: bool
    last_run: Optional[datetime]    # None: never
    last_result: int                # see schedules.windows_result_in_words
    next_run: Optional[datetime]
    missed: int
    xml: str                        # see schedules.difference


# ------------------------------------------------------------------ the verbs

def tasks() -> list[Task]:
    """Every task of flograph's that this account may see."""
    with _scheduler() as service:
        return _tasks(service)


def put(schedule: Schedule, launch: Launch) -> Task:
    """Make the task of this schedule, or change it to what the schedule says
    now: its times, paused or not, and which flograph it starts. `launch` is
    `launch.run_launch(schedules.path_of(schedule.id))`."""
    with _scheduler() as service:
        user = f"{service.get('ConnectedDomain')}\\{service.get('ConnectedUser')}"
        xml = schedules.task_xml(schedule, launch, user, datetime.now())
        name = schedules.task_name(schedule)
        folder = _folder(service) or _make_folder(service)

        def register(xml: str) -> dict[str, Task]:
            folder.child("RegisterTask(QString,QString,int,QVariant,QVariant,"
                         "int,QVariant)", name.rpartition("\\")[2], xml,
                         _CREATE_OR_UPDATE, user, None, _SIGNED_IN_ONLY, None)
            return its_tasks()

        def its_tasks() -> dict[str, Task]:
            return {task.name: task for task in _tasks(service)
                    if task.id == schedule.id}

        before = its_tasks()
        found = register(xml)
        made = found.pop(name, None)
        if made is None:
            raise Refused("Windows took the schedule, but has no task for it.")
        if wrong := schedules.not_kept(xml, made.xml):
            words = (f"Windows won't take it as it is. It puts something else "
                     f"for: {', '.join(wrong)}.")
            try:                    # it would run like that from now on
                if name in before:
                    register(before[name].xml)
                else:
                    _delete(service, name)
            except Refused as exc:
                raise Refused(f"{words} It could not be taken back: {exc} "
                              f"Remove it in Windows Task Scheduler.",
                              left=True) from exc
            raise Refused(words)
        for old in found:           # the flow has another name by now
            _delete(service, old)
        return made


def pause(schedule: Schedule, paused: bool = True,
          launch: Optional[Launch] = None) -> Task:
    """Switch the task off, or on again.

    On again, it is made anew when `launch` is given and its times are still
    flograph's: the first time Windows goes by must not lie in the past, or it
    may take the pause for runs it has missed. Also when it has no time that
    is still to come: its trigger is switched off then, and not the task."""
    with _scheduler() as service:
        task = _task_of(service, schedule.id)
        ours = schedules.same_times(schedules.read_task(task.xml).when,
                                    schedule.when)
        if paused or launch is None or not ours:
            _one(service, task.name).call("SetEnabled(bool)", not paused)
            task = _task_of(service, schedule.id)
            if task.enabled == paused:
                raise Refused("Windows left it switched "
                              + ("on." if paused else "off."))
            if paused or launch is None or task.next_run is not None:
                return task
    return put(schedule, launch)


def run_now(schedule: Schedule) -> None:
    """Have Windows start it, just as it will when it is due: the same program,
    account and surroundings. The run's own record says how it goes."""
    with _scheduler() as service:
        task = _one(service, _task_of(service, schedule.id).name)
        task.child("Run(QVariant)", None)


def stop(schedule: Schedule) -> None:
    """Have Windows end the program it started. See `processes` for ending
    what that has started in turn."""
    with _scheduler() as service:
        name = _task_of(service, schedule.id).name
        _one(service, name).call("Stop(int)", 0)


def remove(id: str) -> None:
    """Take the task of this schedule out of Windows. None there is fine."""
    with _scheduler() as service:
        for task in _tasks(service):
            if task.id == id:
                _delete(service, task.name)
        if any(task.id == id for task in _tasks(service)):
            raise Refused("Windows still has the task. Remove it in Task "
                          "Scheduler.")


# ------------------------------------------------------------- off the window

class _Teller(QObject):
    came = Signal(int, object, str)


#: What is still to be done. One thread does it, so that what is asked last is
#: also done last, and Windows' objects are never on two threads at once.
_orders: "SimpleQueue[Callable[[], None]]" = SimpleQueue()
#: That thread, from the first question on. Not a ThreadPoolExecutor's: Python
#: waits for those before it ends, and a drive can take minutes to say no.
_worker: Optional[threading.Thread] = None
#: Brings the answers over. One for good: a Qt object for each question would
#: be let go of on whichever thread is done with it last.
_teller: Optional[_Teller] = None
#: who waits for which answer, by its number
_waiting: dict[int, Callable[[Any, str], None]] = {}
_numbers = itertools.count(1)
#: held while an answer is handed over, and by `see_out` to have no more of it
_door = threading.Lock()


def ask(done: Callable[[Any, str], None], verb: Callable, *args: Any) -> None:
    """Do `verb(*args)` on a thread. `done(answer, refused)` is called on this
    one when it is over; `refused` is why not, in words, or ""."""
    global _teller, _worker
    if _teller is None:
        _teller = _Teller()
        _teller.came.connect(_answered, Qt.QueuedConnection)
    number = next(_numbers)
    _waiting[number] = done
    _orders.put(partial(_work, number, verb, args))
    if _worker is None:
        _worker = threading.Thread(target=_work_on, daemon=True,
                                   name="flograph-schedules")
        _worker.start()


def _answered(number: int, answer: Any, refused: str) -> None:
    done = _waiting.pop(number, None)
    if done is not None:
        done(answer, refused)


def _work_on() -> None:
    while True:
        _orders.get()()


def _work(number: int, verb: Callable, args: tuple) -> None:
    answer, refused = None, ""
    try:
        answer = verb(*args)
    except (Refused, ValueError) as exc:
        refused = str(exc)
    except Exception as exc:        # never silence: the window is waiting
        refused = f"{type(exc).__name__}: {exc}"
    with _door:
        if number in _waiting:
            _teller.came.emit(number, answer, refused)


def see_out(timeout: float = 10.0) -> None:
    """Tell nobody any more, and wait until what was asked is done: for leaving
    the process. PySide then deletes every Qt object that Python owns, and
    neither the one the answers come through nor Windows' own may be in use on
    the other thread. A drive that doesn't answer is not waited for longer."""
    with _door:
        _waiting.clear()
    if _worker is not None:
        done = threading.Event()
        _orders.put(done.set)
        done.wait(timeout)


# ------------------------------------------------------------- Windows itself

class _Com:
    """One object of Windows' service. What it refuses is raised."""

    def __init__(self, ax) -> None:
        self._ax, self._said = ax, []
        said = self._said
        # A function, and called on the spot. PySide would watch the owner of
        # a method, and take the connection apart on whichever thread drops it.
        ax.exception.connect(
            lambda code, _source, what, _help: said.append((code, what)),
            Qt.DirectConnection)

    def _checked(self, value: Any) -> Any:
        if self._said:
            (code, what), *_more = self._said
            self._said.clear()
            code &= 0xFFFFFFFF
            raise Refused(f"Windows refused: {_reason(code, what)}", code)
        return value

    def get(self, name: str) -> Any:
        return self._checked(self._ax.dynamicCall(name))

    def call(self, name: str, *args: Any) -> Any:
        return self._checked(self._ax.dynamicCall(name, list(args)))

    def child(self, name: str, *args: Any) -> "_Com":
        found = self._checked(self._ax.querySubObject(name, *args))
        if found is None:
            raise Refused(f"Windows gave no answer to "
                          f"{name.partition('(')[0]}.")
        return _Com(found)


def _reason(code: int, what: str) -> str:
    """Windows' own words, or its words for the number when it has none."""
    what = (what or "").strip()
    if not what or what[0] == "<":      # Qt says <no description> then
        words = getattr(ctypes, "FormatError", str)     # only Windows has it
        what = words(ctypes.c_int32(code).value).strip()
        if words is str or what[:1] == "<":
            what = "it gives no reason"
    return f"{what} (0x{code:08X})"


@contextmanager
def _scheduler() -> Iterator[_Com]:
    """Windows' service, for as long as the `with` lasts."""
    if os.environ.get("FLOGRAPH_SCHEDULER", "").strip().lower() == "off":
        raise Refused("Schedules are switched off here: FLOGRAPH_SCHEDULER is "
                      "set to off.")
    if sys.platform != "win32":
        raise Refused("Only Windows has a Task Scheduler.")
    with _com():
        ax = _new_service()
        try:
            service = _Com(ax)
            service.call("Connect(QVariant,QVariant,QVariant,QVariant)",
                         None, None, None, None)
            if not service.get("Connected"):
                raise Refused("Windows Task Scheduler does not answer.")
            yield service
        finally:
            _let_go(ax)


@contextmanager
def _com() -> Iterator[None]:
    """COM for this thread. Qt starts it for the window's own and no other."""
    ole = ctypes.windll.ole32
    ours = ole.CoInitializeEx(None, 2) >= 0     # it may run already, otherwise
    try:
        yield
    finally:
        if ours:
            ole.CoUninitialize()


def _new_service():
    """Windows' service as an object, connected to nothing yet."""
    ax = QAxObject("Schedule.Service") if QAxObject is not None else None
    if ax is None or ax.isNull():
        raise Refused("Windows Task Scheduler can't be reached from here.")
    return ax


def _let_go(ax) -> None:
    """The service, and with it every object that came from it, now and on
    this thread. Not whenever and wherever Python collects them."""
    shiboken6.delete(ax)


def _folder(service: _Com) -> Optional[_Com]:
    try:
        return service.child("GetFolder(QString)", schedules.TASKS)
    except Refused as exc:
        if exc.code in _NOT_THERE:
            return None
        raise


def _make_folder(service: _Com) -> _Com:
    root = service.child("GetFolder(QString)", "\\")
    return root.child("CreateFolder(QString,QVariant)",
                      schedules.TASKS.strip("\\"), None)


def _tasks(service: _Com) -> list[Task]:
    folder = _folder(service)
    if folder is None:
        return []
    listed, found = folder.child("GetTasks(int)", _HIDDEN_TOO), []
    for number in range(1, (listed.get("Count") or 0) + 1):
        task = listed.child("Item(QVariant)", number)
        path = task.get("Path")
        if match := _NAME.fullmatch(path.rpartition("\\")[2]):
            found.append(Task(
                id=match[1], name=path, enabled=bool(task.get("Enabled")),
                running=task.get("State") == _RUNNING,
                last_run=_moment(task.get("LastRunTime")),
                last_result=(task.get("LastTaskResult") or 0) & 0xFFFFFFFF,
                next_run=_moment(task.get("NextRunTime")),
                missed=task.get("NumberOfMissedRuns") or 0,
                xml=task.get("Xml") or ""))
    return found


def _task_of(service: _Com, id: str) -> Task:
    for task in _tasks(service):
        if task.id == id:
            return task
    raise Refused("Windows has no task for this schedule any more.")


def _one(service: _Com, name: str) -> _Com:
    folder, _slash, name = name.rpartition("\\")
    return service.child("GetFolder(QString)", folder).child(
        "GetTask(QString)", name)


def _delete(service: _Com, name: str) -> None:
    folder, _slash, name = name.rpartition("\\")
    service.child("GetFolder(QString)", folder).call(
        "DeleteTask(QString,int)", name, 0)


def _moment(value: Any) -> Optional[datetime]:
    """A time as Windows gives it, or None for what it says instead of never,
    a day in 1899 or in 1999."""
    if value is not None and not isinstance(value, datetime):
        value = value.toPython()
    return value if value is not None and value.year > 2000 else None
