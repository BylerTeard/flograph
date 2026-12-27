"""What the main window knows of the schedules, and where it shows it.

A schedule runs its flow with no window there, so a window finds out by
looking: the schedules' own files, the record of each one's last run, and the
tasks in Windows. `look` reads all that on a thread. From it come the clock in
the title bar, the words after a save, the notes on the start screen, and one
notice in the corner when flograph opens and a run has gone wrong since
somebody last looked. `schedule_dialog` is the window for the rest.

Without a schedule nothing is read and nothing is shown, but in the Schedule
window: Windows can still have the task of one that is gone.

All of it is off until somebody ticks Settings > General > Schedules (`ON`):
then no way in is shown either, and nothing here looks at anything.
"""
from __future__ import annotations

import os
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

import shiboken6
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from flograph import schedules
from flograph.engine import runlog
from flograph.launch import Launch, module_importable, run_launch
from flograph.schedules import Result, Schedule, When, Written

from . import update_check

if TYPE_CHECKING:  # pragma: no cover - typing only
    from flograph.engine.runlog import Run

    from .windows_tasks import Task

#: The setting that all of this waits for.
ON = "schedules/enabled"
#: Which failures the notice has been shown for, or the window.
TOLD = "schedules/told"
TOLD_MOST = 100
#: Windows starts a run that was missed some ten minutes after it can. Only
#: then can anybody say that it did not run.
AGAIN_MS = 15 * 60_000
#: How old what is known may be before the window, coming to the front, looks
#: again.
STALE_S = 60
#: How long the status line says how an order ended.
SAID_MS = 8000


def has_task_scheduler() -> bool:
    """Whether flograph makes the schedule itself. Elsewhere cron does."""
    return sys.platform == "win32"


_importable = lru_cache(maxsize=1)(module_importable)   # starts a Python


def launch_for(id: str) -> Launch:
    """What starts this schedule. To be asked on a thread."""
    return run_launch(schedules.path_of(id), probe=_importable)


# --------------------------------------------------------- how a schedule stands

#: What can be wrong with a schedule besides how its last run went, and how
#: much that says about the next one.
_LIGHTS = {"lost": "red", "flow": "red", "task": "red", "odd": "red",
           "renamed": "red", "gone": "red", "moved": "red", "newer": "amber",
           "program": "amber", "switched": "amber", "file": "grey",
           "unasked": "grey", "times": ""}
#: The ones with which nothing runs by itself, whatever the schedule says.
STILL = ("lost", "flow", "task", "file", "odd", "renamed", "gone", "moved",
         "switched")
#: Those, and the ones that run at times which the schedule can't tell.
_OTHER_TIMES = (*STILL, "times", "newer", "unasked")
FLOW_GONE = ("The flow is not there any more, or the drive it is on can't be "
             "reached.")
#: What nobody has done here, of what keeps one from running, and what the
#: notice says of it.
_NEWS = {"renamed": "This PC has another name now.",
         "gone": "The flograph it starts is no longer there.",
         "moved": "flograph's folder has moved."}
#: Windows' next time is no more than this away from the schedule's: the clocks
#: may change that day.
_SAME_DAY = timedelta(hours=12)


@dataclass(frozen=True)
class Standing:
    """How one schedule stands."""

    schedule: Schedule
    result: Result
    run: "Optional[Run]" = None         # its last one
    task: "Optional[Task]" = None       # None: there is none, or nobody knows
    #: "lost": its file is gone or damaged; "newer": a later flograph has
    #: written it, and nothing in `schedule` but the flow is so; "flow": the
    #: flow is gone; "task": Windows has no task for it; "file": nor has it
    #: ever had one, see `Schedule.as_file`; "odd": it has one that can't be
    #: read; "unasked": it can't be asked; "renamed": this PC had another name
    #: when it was made; "gone": the flograph it starts is; "moved": Windows
    #: looks for its file in another folder; else see `schedules.Difference`
    trouble: str = ""
    words: str = ""                     # about that
    #: when all this was so
    at: datetime = field(default_factory=datetime.now, compare=False)

    @property
    def light(self) -> str:
        """green | amber | red | grey"""
        lights = {self.result.light, _LIGHTS.get(self.trouble, "")}
        return next((light for light in ("red", "amber", "grey")
                     if light in lights), "green")

    @property
    def needs_a_look(self) -> bool:
        return (self.result.light == "red" or self.result.kind == "not_made"
                or self.result.light == "amber" and (
                    self.result.kind == "running")
                or _LIGHTS.get(self.trouble) in ("red", "amber"))

    @property
    def is_ours(self) -> bool:
        """Whether it is this PC's, by whatever name that went."""
        return (self.schedule.is_here or self.trouble == "renamed"
                or self.task is not None)

    @property
    def is_news(self) -> bool:
        """Whether somebody is to be told who didn't ask."""
        return self.result.light == "red" or (
            self.trouble in _NEWS and not self.schedule.paused)

    @property
    def times(self) -> Optional[When]:
        """When it runs: Windows goes by its own times if somebody has set some
        there. None for ones that flograph has no words for."""
        return (schedules.read_task(self.task.xml).when
                if self.trouble == "times" and self.task else
                self.schedule.when)


def read_standings(which_program: bool = False) -> list[Standing]:
    """Every schedule in this user folder. Waits for the disk and for Windows,
    so it belongs on a thread. `which_program` also looks at which flograph
    each task starts, for which it starts Python once."""
    from .windows_tasks import Refused
    tasks, unasked, found = {}, "", []
    if has_task_scheduler():
        try:
            tasks = _tasks()
        except Refused as exc:
            unasked = (f"Windows can't be asked just now whether it still runs "
                       f"by itself. {exc}")
    now = datetime.now()
    for one in schedules.here():
        with suppress(Exception):       # one that is odd hides no other
            found.append(_stand(one, tasks, unasked, which_program, now))
    return found + _lost({one.schedule.id for one in found}, tasks)


def _and_read(verb, *args) -> tuple:
    """Do it, and read what is so after it: None if that can't be done."""
    answer, found = verb(*args), None
    with suppress(Exception):
        found = read_standings(True)
    return answer, found


def _tasks() -> "dict[str, Task]":
    """By id."""
    from . import windows_tasks
    return {task.id: task for task in windows_tasks.tasks()}


def _stand(schedule: Schedule, tasks: "dict[str, Task]", unasked: str,
           which_program: bool, now: datetime) -> Standing:
    run = runlog.last(schedule.flow, schedule.id)
    task = tasks.get(schedule.id)
    written = _written(task)
    trouble = words = ""
    mine, other_times = schedule, written is not None and (
        not schedules.same_times(written.when, schedule.when))
    if not schedule.is_here:
        # Nobody but this PC can have put it there. What cron has nobody knows.
        if task is not None or not has_task_scheduler():
            trouble, words = "renamed", (
                f"This PC was called {schedule.computer} when this schedule "
                f"was made, so it does not run.")
            mine = replace(schedule, computer=schedules.this_computer())
            other_times = True
    elif not os.path.isfile(schedule.flow):
        trouble, words = "flow", FLOW_GONE
    elif unasked:
        trouble, words = "unasked", unasked
    elif task is None and has_task_scheduler():
        trouble, words = ("file", (
            "Its task isn't in Windows yet. It was saved as a file, for you or "
            "whoever looks after this PC to import in Windows Task Scheduler."
        )) if schedule.as_file else ("task", (
            "It is no longer in Windows, so it doesn't run by itself."))
        other_times = schedule.as_file      # and so nothing to be missed
    elif written is not None:
        trouble, words = _difference(schedule, task, written, which_program,
                                     now)
        other_times = other_times or trouble == "times"
    elif task is not None:
        trouble, words = "odd", ("What Windows Task Scheduler has for it can't "
                                 "be read, so it doesn't run by itself.")
    result = schedules.result(mine, run, now, other_times)
    if result.kind == "not_yet" and trouble in STILL:
        result = result._replace(words="Not run yet.")      # nor at any time
    return Standing(schedule, result, run, task, trouble, words, now)


def _written(task: "Optional[Task]") -> Optional[Written]:
    """What the task says. None if there is none, or nothing to be read."""
    with suppress(ValueError):
        return schedules.read_task(task.xml) if task else None
    return None


def _difference(schedule: Schedule, task: "Task", written: Written,
                which_program: bool, now: datetime) -> tuple[str, str]:
    if missing := schedules.gone(written):
        return "gone", (f"The flograph that this schedule starts is no longer "
                        f"there: {missing}")
    if missing := schedules.moved(written):
        return "moved", (f"Windows looks for this schedule where it is no "
                         f"longer: {missing}")
    if task.enabled and task.next_run is None and not schedule.paused:
        return "switched", ("Windows Task Scheduler has no next time for it: "
                            "its trigger there is switched off, or over.")
    due = schedules.next_due(schedule.when, now)
    if (task.enabled and task.next_run and due and not schedule.paused
            and schedules.same_times(written.when, schedule.when)
            and task.next_run - due > _SAME_DAY):
        return "times", (f"Windows Task Scheduler has a later start date for "
                         f"it, so it runs next "
                         f"{schedules.moment_in_words(task.next_run, now)}. "
                         f"That counts until you save the schedule again.")
    launch = launch_for(schedule.id) if which_program else Launch(
        [""], None, "", "")
    found = schedules.difference(schedule, launch, task.xml)
    if found is None or found.kind == "program" and not which_program:
        return "", ""
    if found.kind == "program":
        return "program", (f"This schedule runs another flograph, at "
                           f"{schedules.starts(written)}.")
    if found.kind == "times" and schedule.as_file and written.when:
        return "times", (f"Until the task that was saved as a file is "
                         f"imported, it runs "
                         f"{lower_first(schedules.often(written.when))}.")
    return tuple(found)


def _lost(known: set[str], tasks: "dict[str, Task]") -> list[Standing]:
    """Schedules that can't be read, and tasks whose schedule has gone. Each of
    their runs fails, and says to look in here."""
    names, found = {}, []
    for path in schedules.files():
        if path.stem in known:
            continue
        try:
            names[path.stem] = schedules.load(path).name
        except schedules.Newer as exc:
            known = known | {path.stem}
            found.append(_newer(path.stem, exc, tasks.get(path.stem)))
        except ValueError:
            names[path.stem] = ""
    ours = os.path.normcase(schedules.folder().absolute())
    names.update({id: task.name.rpartition("\\")[2].rpartition(" ")[0]
                  for id, task in tasks.items() if (written := _written(task))
                  and ours in os.path.normcase(written.program[1])})
    return found + [Standing(
        Schedule(id, f"{name or f'Schedule {id}'}.flograph",
                 When("daily", 0, 0), computer=schedules.this_computer()),
        Result("failed", "red", "Can't be read."), task=tasks.get(id),
        trouble="lost",
        words="What this schedule says is gone or damaged, so it can't run. "
              "Remove it and make it again.")
        for id, name in names.items() if id not in known]


def _newer(id: str, its: schedules.Newer, task: "Optional[Task]"
           ) -> Standing:
    """It may well run, by the flograph that made it."""
    return Standing(
        Schedule(id, its.flow, When("daily", 0, 0),
                 computer=its.computer or schedules.this_computer()),
        Result("not_yet", "grey", ""), task=task, trouble="newer",
        words="Made by a newer flograph. Update this one to change it.")


# ------------------------------------------------------------------- in words

def _still_have(names: list[str]) -> str:
    """Why schedules can't be turned off."""
    some = names if len(names) < 4 else [*names[:3], f"{len(names) - 3} more"]
    has = "has a schedule" if len(names) == 1 else "have schedules"
    return f"{schedules.listed(some)} still {has} on this PC."


def lower_first(words: str) -> str:
    return words[:1].lower() + words[1:]


def short_moment(moment: datetime, now: datetime) -> str:
    """For a column: "yesterday 07:30", "Monday 07:30", "1 December 08:02"."""
    away = abs((moment.date() - now.date()).days)
    day = schedules.day_in_words(moment, now).removeprefix("on ")
    if 1 < away < 7:
        day = day.partition(" ")[0]
    elif away >= 7:
        day = day.partition(" ")[2]
    return f"{day} {moment:%H:%M}"


def note_of(one: Standing, now: datetime) -> str:
    """For the start screen: "runs every weekday at 07:30"."""
    kind = one.result.kind
    if one.trouble == "file":
        return "doesn't run by itself yet"
    if one.trouble in STILL:
        return "no longer runs by itself"
    if kind in ("failed", "nothing") and one.run and one.run.started:
        what = "failed" if kind == "failed" else "made nothing"
        return (f"last run {what} "
                f"{schedules.moment_in_words(one.run.started, now)}")
    if kind == "paused":
        return "its schedule is paused"
    if one.trouble == "newer":
        return "its schedule was made by a newer flograph"
    if kind in ("did_not_run", "running", "not_made"):
        return lower_first(one.result.words).rstrip(".")
    if one.trouble == "times":
        return "its times were changed in Windows"
    if one.trouble == "unasked":
        return "has a schedule"
    week = one.schedule.when.days
    if one.schedule.when.kind == "days" and 2 < len(week) < 5:
        return f"runs {len(week)} days a week at {one.schedule.when.at}"
    return f"runs {lower_first(schedules.often(one.schedule.when))}"


def tip_of(one: Standing, now: datetime) -> str:
    """For the clock in the title bar."""
    says = [] if one.schedule.paused or one.trouble in _OTHER_TIMES else [
        f"Runs {lower_first(schedules.often(one.schedule.when))}."]
    if one.run is not None and one.run.started and one.result.kind not in (
            "running", "paused", "did_not_run"):
        says.append(f"Last run "
                    f"{schedules.moment_in_words(one.run.started, now)}: "
                    f"{lower_first(one.result.words)}")
    else:
        says.append(one.result.words)
    return " ".join(filter(None, [*says, one.words]))


def news_of(wrong: list[Standing]) -> tuple[str, str]:
    """What the notice says: a line, and a smaller one."""
    if len(wrong) > 1:
        names = [one.schedule.name for one in wrong]
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        return (f"{len(wrong)} scheduled flows need a look",
                f"{', '.join(names[:3])}{more}. Click to see them.")
    one, = wrong
    name, run = one.schedule.name, one.run
    if one.trouble == "lost":
        return f"The schedule of {name} can't be read", "Click to see more."
    if one.trouble in _NEWS:
        return (f"{name} no longer runs by itself",
                f"{_NEWS[one.trouble]} Click to see more.")
    if one.result.kind == "did_not_run":
        return (f"{name} {lower_first(one.result.words).rstrip('.')}",
                "Click to see its schedule.")
    if run is not None and run.news[0]:
        return run.news
    return f"{name} was not made", f"{one.result.words} Click to see more."


def _mark(one: Standing) -> str:
    """This failure and no other, for the list of what has been told. What
    keeps it from starting is another one each time that it was due."""
    if one.trouble in _NEWS or one.result.kind == "did_not_run":
        due = schedules.last_due(one.schedule.when, one.at)
        return " ".join(filter(None, [
            one.schedule.id, one.words if one.trouble in _NEWS else "",
            due and f"{due:%Y%m%d-%H%M}"]))
    return f"{one.schedule.id} {one.run.path.stem if one.run else ''}"


# ------------------------------------------------------------ in the main window

class ScheduleWatch(QObject):
    """The schedules, as `window` shows them."""

    changed = Signal()

    def __init__(self, window) -> None:
        super().__init__(window)
        self._window = window
        self.known: list[Standing] = []
        self.on = self._is_wanted()
        #: why it could not be read, or ""
        self.why_not = ""
        #: an answer is on its way
        self.looking = False
        #: there has been one, or there was nothing to ask
        self.looked = False
        self._looks, self._looked_at = 0, 0.0
        self._dialog = None
        #: a look that is under way is to be told of
        self._telling = False
        #: Windows has had its time to catch up with what was missed
        self._waited = False
        self._news: list[Standing] = []
        self._notice: Optional[update_check.NoticeToast] = None
        #: the flow that is scheduled, when it was saved under another name
        self._left_behind = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._look_again)
        QApplication.instance().focusWindowChanged.connect(self._on_focus)

    # ----------------------------------------------------------- on, or not

    def _is_wanted(self) -> bool:
        """A schedule makes a task in Windows, which flograph doesn't offer
        unasked, and which a work computer may not allow. Where this PC has a
        schedule all the same, as after a reset of the settings, they stay on:
        nothing is to run by itself with no sign of it here."""
        return self._window.settings.value(ON, False, type=bool) or bool(
            self.still_here())

    def still_here(self) -> list[str]:
        """The flows that have a schedule on this PC. The folder says so now;
        what was known a while ago only helps where it can't. Of one that was
        made under another name of the PC only its task in Windows says that it
        is this one's: without a Task Scheduler it can be anybody's."""
        found = schedules.of_this_computer()
        there = {path.stem for path in schedules.files()}
        for one in self.known:
            id = one.schedule.id
            if one.is_ours and (id in found or one.task and (
                    one.trouble == "lost" or id in there)):
                found[id] = one.schedule.name
        return sorted(found.values(), key=str.casefold)

    def why_not_off(self) -> str:
        """What keeps them from being turned off, or ""."""
        still = self.still_here()
        return (f"{_still_have(still)}\n\nRemove "
                f"{'it' if len(still) == 1 else 'them'} in the list that opens "
                f"now, so that nothing runs by itself unseen. After that, "
                f"schedules can be turned off.") if still else ""

    def settle(self) -> bool:
        """The setting may be another one now. Whether they are on."""
        was, self.on = self.on, self._is_wanted()
        if self.on:
            self._window.settings.setValue(ON, True)    # also the next time
        if self.on and not was:
            self.look()
        elif was and not self.on:
            self._timer.stop()
            asked, self._telling = self.looked or self.looking, False
            self._news, self._left_behind = [], ""
            self._close_notice()
            if self._dialog is not None:
                self._dialog.hide()
            self._took([])
            if not asked and has_task_scheduler():
                self._read()        # it may have one that nobody knows of yet
        return self.on

    # ------------------------------------------------------------- looking

    def look(self, tell: bool = False) -> None:
        """Read everything again, on a thread; `changed` when it is here."""
        if not shiboken6.isValid(self) or not self.on:
            return                  # asked for in a while, and closed since
        self._telling = self._telling or tell
        self._read()

    def _read(self) -> None:
        self._looked_at = time.monotonic()
        if not schedules.folder().is_dir() and not has_task_scheduler():
            self.why_not, self.looked = "", True
            if self.known:
                self._took([])
            return                  # but Windows can have tasks all the same
        from . import windows_tasks
        self._looks += 1
        this, self.looking = self._looks, True

        def done(found, refused: str) -> None:
            if shiboken6.isValid(self) and this == self._looks:
                self.looking, self.looked, self.why_not = False, True, refused
                self._took(self.known if refused else found)
        windows_tasks.ask(done, read_standings, self._is_open())

    def order(self, done, verb, *args) -> None:
        """Have it carried out on the thread, and what is known after that
        read there as well. `done` gets the answer first: a window that said
        "saved" before would go on showing for a while what was there."""
        def answered(answer, refused: str) -> None:
            found = None
            if not refused:
                answer, found = answer
            done(answer, refused)
            if not shiboken6.isValid(self):
                return
            if found is None:
                self.look()
            else:
                self._looked_at, self.looked = time.monotonic(), True
                self.why_not = ""
                self._took(found)
        from . import windows_tasks
        windows_tasks.ask(answered, _and_read, verb, *args)

    def _took(self, found: list[Standing]) -> None:
        self.known = found
        if not self.on:
            # They were turned off before this was known, or done. If this PC
            # does have a schedule they come on again.
            still = self.still_here() if found else []
            if still:
                self._window._show_schedules_or_not()
                self._notice = update_check.NoticeToast(
                    self._window, "Schedules are still on",
                    f"{_still_have(still)} Click to see the list.",
                    name="schedule_toast",
                    on_click=lambda: self.show(all_of_them=True))
                self._notice.show_in_corner()
            else:
                self.known, self.looked = [], False
        self._show_clock()
        self.changed.emit()
        if self._telling:
            self._telling = False
            self._tell()

    def _look_again(self) -> None:
        self._waited = True
        self.look(tell=True)

    def _on_focus(self, *_args) -> None:
        if not self._window.isActiveWindow() and not (
                self._is_open() and self._dialog.isActiveWindow()):
            return
        if not self.on:         # another window may have turned them on
            if time.monotonic() - self._looked_at > STALE_S:
                self._looked_at = time.monotonic()
                self._window._show_schedules_or_not()
            return
        self._show_notice()
        if self._looks and time.monotonic() - self._looked_at > STALE_S:
            self.look()

    def of(self, path) -> Optional[Standing]:
        """How this computer's schedule of the flow at `path` stands. One made
        under this name comes before one from when it had another."""
        wanted = os.path.normcase(os.path.abspath(path)) if path else None
        return min((one for one in self.known if one.is_ours
                    and one.trouble != "lost" and wanted
                    and os.path.normcase(one.schedule.flow) == wanted),
                   key=lambda one: one.trouble == "renamed", default=None)

    # -------------------------------------------------------------- telling

    def _told(self) -> list[str]:
        told = self._window.settings.value(TOLD, []) or []
        return [told] if isinstance(told, str) else list(told)

    def seen(self, those: Iterable[Standing]) -> None:
        """Somebody has these in front of them: no notice about them."""
        told = self._told()
        new = [mark for one in those if one.is_news
               and (mark := _mark(one)) not in told]
        if new:
            self._window.settings.setValue(TOLD, [*told, *new][-TOLD_MOST:])

    def _tell(self) -> None:
        told = self._told()
        wrong = [one for one in self.known if one.is_news
                 and _mark(one) not in told]
        late = [one for one in wrong if one.result.kind == "did_not_run"
                and one.trouble not in _NEWS
                and one.schedule.catch_up and has_task_scheduler()]
        if late and not self._waited:
            wrong = [one for one in wrong if one not in late]
            self._timer.start(AGAIN_MS)
        self._news = wrong
        self._show_notice()

    def _show_notice(self) -> None:
        """As soon as somebody is at the window: it goes by itself."""
        if not self._news or self._is_open() or not (
                self._window.isActiveWindow()):
            return
        wrong, self._news = self._news, []
        self.seen(wrong)
        id = wrong[0].schedule.id
        self._notice = update_check.NoticeToast(
            self._window, *news_of(wrong), name="schedule_toast",
            on_click=lambda: self.show(all_of_them=True, id=id))
        self._notice.show_in_corner()

    # --------------------------------------------------------- in the window

    def _is_open(self) -> bool:
        return self._dialog is not None and self._dialog.isVisible()

    def show(self, all_of_them: bool = False, id: str = "",
             page: str = "") -> None:
        """The Schedule window, at the open flow or at the list. `page` is the
        report page it was asked for from."""
        if not self.on:
            return
        if self._dialog is None:
            from .schedule_dialog import ScheduleDialog
            self._dialog = ScheduleDialog(self._window, self)
        self._news = []
        self._close_notice()
        self._dialog.open_at(all_of_them, id, page)

    def _close_notice(self) -> None:
        if self._notice is not None:
            self._notice.close()
            self._notice = None

    def follow(self, saved: bool = False) -> None:
        """Another flow is open, or this one was edited, or saved just now."""
        self._show_clock()
        if self._is_open():
            self._dialog.follow(saved)

    def say(self, words: str, light: str) -> None:
        """How something ended that was asked for in the Schedule window, when
        that has been closed since."""
        if light != "red":
            self._window.show_status(words, SAID_MS)
            return
        self._notice = update_check.NoticeToast(
            self._window, "Schedule could not do what you asked for",
            f"{words} Click to see more." if self.on else words,
            name="schedule_toast", on_click=self.show)
        self._notice.show_in_corner()

    def _show_clock(self) -> None:
        one = self.of(self._window._project_path)
        self._window.show_schedule_clock(
            one.light if one else "", tip_of(one, datetime.now()) if one
            else "")

    # --------------------------------------------------------------- saving

    def saved_as(self, before: Optional[str]) -> None:
        """The flow goes on in another file, and its schedule does not."""
        old, new = self.of(before), self._window._project_path
        if old is not None and old is not self.of(new):
            self._left_behind = Path(before).stem

    def forget_name(self) -> None:
        """Another flow is taking the place of this one."""
        self._left_behind = ""

    def says_after_save(self) -> str:
        """For the line after a save: what the schedule makes of it."""
        one = self.of(self._window._project_path)
        name, self._left_behind = self._left_behind, ""
        if one is None:
            return f"The schedule still runs {name}." if name else ""
        if one.schedule.paused or one.trouble in _OTHER_TIMES:
            return ""
        now = datetime.now()
        due = schedules.next_due(one.schedule.when, now)
        return ("" if due is None else "the schedule uses this version from "
                + schedules.moment_in_words(due, now).removeprefix("on "))
