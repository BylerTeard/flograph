"""When a flow runs by itself, and what is known about it.

A schedule is one small file, `<user folder>/schedules/<id>.json`, and that
file says all of it: which flow, when, with which values. The task that Windows
holds, or the line in a crontab, only starts `flograph run --schedule <file>`.
So a value can change without the task, and no value stands on a command line
where others can read it. Nothing of it is in the project: a colleague who is
handed the flow is not handed its schedule.

Here are the file, the dates (`next_due`, `last_due`), the words for them, the
one rule for how a schedule is doing (`result`), and the task as the text
Windows takes. Making the task is `ui.windows_tasks`.

Times are this computer's own, with no time zone: 07:00 stays 07:00 when the
clocks change. What can't be done is a ValueError whose text is for the user.

Qt-free, and light: the process that looks after a scheduled run reads it.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shlex
import socket
import subprocess
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from flograph.launch import Launch
from flograph.paths import user_data_dir

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
        "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December")

#: Later than this without a run, and it did not run. Windows can take a while
#: over it on a PC that has just been switched on.
GRACE_S = 20 * 60
#: A run may be noted as a little before its time: the clock was put right.
_EARLY = timedelta(minutes=1)
#: Windows lets nobody read a schedule while another window saves it. This
#: long, and it is something else that keeps it from being read.
_SAVED_WITHIN_S = 0.5
#: flograph ends a run at its time limit, and says so. Windows' own limit comes
#: this much later, for when flograph could not.
_WINDOWS_WAITS = 15


# ----------------------------------------------------------------------- when

@dataclass(frozen=True)
class When:
    """The times at which a flow is to run."""

    kind: str                       # "daily" | "weekdays" | "days" | "monthly"
    hour: int
    minute: int
    days: tuple[int, ...] = ()      # 0 = Monday, for "days"
    #: 1 to 28, or 0 for the last day, for "monthly". Not 29 to 31: the months
    #: that have no such day would be left out.
    day: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "days", tuple(sorted(set(self.days))))
        if (self.kind not in ("daily", "weekdays", "days", "monthly")
                or self.hour not in range(24) or self.minute not in range(60)
                or self.day not in range(29)
                or not set(self.days) <= set(range(7))):
            raise ValueError(f"flograph can't keep to such times: {self}")

    @property
    def at(self) -> str:
        return f"{self.hour:02}:{self.minute:02}"


def _week(when: When) -> Optional[tuple[int, ...]]:
    """The days of the week it runs on, or None if it goes by the month."""
    return {"daily": tuple(range(7)), "weekdays": tuple(range(5)),
            "days": when.days, "monthly": None}[when.kind]


def same_times(one: Optional[When], other: Optional[When]) -> bool:
    """Monday to Friday, ticked one by one, is every weekday."""
    if one is None or other is None:
        return False
    return (_week(one), one.at) == (_week(other), other.at) and (
        one.kind != "monthly" or one.day == other.day)


def _is_due(when: When, day: date) -> bool:
    week = _week(when)
    if week is not None:
        return day.weekday() in week
    return day.day == (when.day
                       or calendar.monthrange(day.year, day.month)[1])


def _nearest(when: When, now: datetime, step: int) -> Optional[datetime]:
    for days in range(32):          # the longest month, and back to today
        day = now.date() + timedelta(days=step * days)
        moment = datetime.combine(day, time(when.hour, when.minute))
        if _is_due(when, day) and (moment > now) == (step > 0):
            return moment
    return None                     # no day is ticked


def next_due(when: When, now: datetime) -> Optional[datetime]:
    """The first time after `now`, or None when no day is ticked."""
    return _nearest(when, now.replace(tzinfo=None), 1)


def last_due(when: When, now: datetime) -> Optional[datetime]:
    """The last time up to `now`, or None when no day is ticked."""
    return _nearest(when, now.replace(tzinfo=None), -1)


# ------------------------------------------------------------------- in words

def listed(words: list[str]) -> str:
    *most, last = words
    return f"{', '.join(most)} and {last}" if most else last


def _nth(number: int) -> str:
    ending = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{'th' if 10 <= number <= 20 else ending}"


def often(when: When) -> str:
    """"Every weekday at 07:30", or "" when no day is ticked."""
    week = _week(when)
    if week is None:
        day = _nth(when.day) if when.day else "last day"
        return f"On the {day} of every month at {when.at}"
    if not week:
        return ""
    if len(week) == 7:
        days = "day"
    elif week == tuple(range(5)):
        days = "weekday"
    else:
        days = listed([DAYS[i] for i in week])
    return f"Every {days} at {when.at}"


def day_in_words(moment: datetime, now: datetime) -> str:
    """"tomorrow", or "on Monday 28 December"."""
    near = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(
        (moment.date() - now.date()).days)
    if near:
        return near
    # not strftime: that one answers in the system's language
    year = f" {moment.year}" if moment.year != now.year else ""
    return (f"on {DAYS[moment.weekday()]} {moment.day} "
            f"{MONTHS[moment.month - 1]}{year}")


def moment_in_words(moment: datetime, now: datetime) -> str:
    """"yesterday at 07:30", or "on Monday 28 December at 07:30"."""
    return f"{day_in_words(moment, now)} at {moment:%H:%M}"


def since_in_words(moment: datetime, now: datetime) -> str:
    """To go after "since": "14:00", or "yesterday at 14:00"."""
    return (f"{moment:%H:%M}" if moment.date() == now.date() else
            moment_in_words(moment, now).removeprefix("on "))


def in_words(when: When, now: datetime) -> str:
    """"Every weekday at 07:30, next on Monday 28 December."""
    due = next_due(when, now)
    if due is None:
        return "Choose at least one day."
    return f"{often(when)}, next {day_in_words(due, now)}."


# --------------------------------------------------------------- one schedule

@dataclass
class Schedule:
    """One flow that runs by itself. Make a new one with `new`."""

    id: str                         # 8 hex letters
    flow: str                       # full path
    when: When
    #: only the ones that differ from the flow
    values: dict[str, str] = field(default_factory=dict)
    #: ids of the steps that made or sent something when it was saved, and when
    #: that was, as ISO time: see `counts_on`
    promised: list[str] = field(default_factory=list)
    promised_at: str = ""
    #: {id: full path} of the reports whose file has the same name each time
    reports: dict[str, str] = field(default_factory=dict)
    catch_up: bool = True           # run later if the PC was off at the time
    wake: bool = False
    note: bool = True               # a note beside a report that is not made
    limit_minutes: int = 240        # 0 for none
    paused: bool = False
    #: Windows would not take its task, so that was saved as a file for
    #: somebody to import, and nobody knows whether anybody has
    as_file: bool = False
    computer: str = ""
    #: Since when it is as it is (`save` sees to it), as ISO time. Nothing
    #: before that counts as missed.
    made: str = ""

    @property
    def name(self) -> str:
        """The flow's name, which is the schedule's as well."""
        file = re.split(r"[\\/]", self.flow)[-1]
        return file.rpartition(".")[0] or file

    @property
    def is_here(self) -> bool:
        """Whether it belongs to this computer. The user folder can follow a
        user from one PC to another, and then so do the files here."""
        return self.computer.lower() == this_computer().lower()


def this_computer() -> str:
    """This computer's name, without the network it happens to be in."""
    return socket.gethostname().partition(".")[0]


def new(flow: str | os.PathLike, when: When, **rest: Any) -> Schedule:
    """A schedule for `flow` on this computer, not saved yet."""
    return Schedule(id=uuid.uuid4().hex[:8], flow=os.path.abspath(flow),
                    when=when, computer=this_computer(), **rest)


# ------------------------------------------------------------------ the files

_ID = re.compile(r"[0-9a-f]{8}")
#: Goes up when a file says something that an older flograph would lose, or
#: take for something else.
FORMAT = 1


class Newer(ValueError):
    """The schedule for `flow` was made by a flograph newer than this one."""

    def __init__(self, path: Path, flow: str, computer: str) -> None:
        super().__init__(f"The schedule at {path} was made by a newer "
                         f"flograph. Update this one to use it.")
        self.flow, self.computer = flow, computer


def folder() -> Path:
    return user_data_dir() / "schedules"


def path_of(id: str) -> Path:
    """The file of a schedule, whether it is there or not."""
    if not _ID.fullmatch(id):
        raise ValueError(f"{id!r} is not the name of a schedule")
    return folder() / f"{id}.json"


def use_folder_of(path: str | os.PathLike) -> None:
    """Take the user folder that the schedule at `path` is in for this
    process, and for what it starts.

    A task starts with none of the variables that were set where the schedule
    was made. Without this, one made with a folder of its own would run with
    the steps, packs and secrets of another. Before anything reads the folder."""
    its = Path(path).absolute().parent.parent
    if os.path.normcase(its) != os.path.normcase(user_data_dir()):
        os.environ["FLOGRAPH_USER_DIR"] = str(its)


def load(path: str | os.PathLike, within: float = _SAVED_WITHIN_S
         ) -> Schedule:
    """Read one schedule. ValueError, in words, when that can't be done.
    `within`: how long to wait for one that is being saved."""
    from flograph.core.container import open_to_read
    path = Path(path)
    try:
        with open_to_read(path, within) as file:
            text = file.read().decode("utf-8")
    except FileNotFoundError:
        raise ValueError(f"There is no schedule at {path}. It was removed, or "
                         f"the folder it was in has moved.") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"The schedule at {path} can't be read: {exc}") from exc
    try:
        kept = json.loads(text)
        if kept.get("format", FORMAT) > FORMAT:
            raise Newer(path, str(kept.get("flow", "")),
                        str(kept.get("computer", "")))
        if not all(isinstance(kept.get(name, ""), str)
                   for name in ("made", "computer", "promised_at")):
            raise TypeError("not a text")
        known = {one.name for one in fields(Schedule)}
        kept = {name: value for name, value in kept.items() if name in known}
        kept["when"] = When(**kept["when"])
        for name in ("values", "reports"):
            kept[name] = {str(k): str(v) for k, v in
                          dict(kept.get(name) or {}).items()}
        kept["promised"] = [str(one) for one in kept.get("promised") or ()]
        # the file's name is what the task goes by
        return Schedule(**{**kept, "id": path.stem, "flow": str(kept["flow"]),
                           "limit_minutes": int(kept.get("limit_minutes",
                                                         240))})
    except Newer:
        raise
    except (AttributeError, KeyError, OverflowError, TypeError,
            ValueError) as exc:
        raise ValueError(f"The schedule at {path} is damaged. Remove it and "
                         f"make it again.") from exc


def save(schedule: Schedule, now: Optional[datetime] = None) -> Path:
    """Write it, whole or not at all.

    When its times, its flow, its computer or whether it is paused have changed,
    it counts as made now (`made`). Otherwise one that is set to 9:00 in the afternoon, or
    goes on after a week's pause, would be told at once that it did not run."""
    path = path_of(schedule.id)
    try:
        before = load(path)
    except Newer:
        raise
    except ValueError:
        before = None
    check(schedule, before)
    if (before is None or not schedule.made or before.paused != schedule.paused
            or before.flow != schedule.flow
            or before.computer != schedule.computer
            or not same_times(before.when, schedule.when)):
        # to the last digit: it can be a moment after the time it is set to
        schedule.made = (now or datetime.now()).isoformat()
    from flograph.core.container import replace_file
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.~{uuid.uuid4().hex[:8]}.tmp")
    try:
        part.write_text(json.dumps({"format": FORMAT, **asdict(schedule)},
                                   indent=1, ensure_ascii=False),
                        encoding="utf-8")
        replace_file(part, path)
    finally:
        part.unlink(missing_ok=True)
    return path


def counts_on(schedule: Schedule, earlier: Iterable, in_flow: Iterable[str]
              ) -> set[str]:
    """The ids of the steps that a run is to miss if they don't run: those that
    made or sent something when the schedule was saved, and those that have
    written a file in one of its runs since, as a step added later does.

    `earlier` are the runs of the flow (`runlog.runs`), `in_flow` the ids of the
    steps it has now. One that is no longer among them is missed once, and not
    at all if no run knows it: the one that told of it has been tidied away
    since, and nobody can say what it was called."""
    since = _moment(schedule.promised_at)
    runs = [run for run in earlier if run.schedule == schedule.id
            and (since is None or run.started and run.started >= since)]
    told = {id for run in runs for id, _label in run.not_made}
    wrote = {file.node_id for run in runs for file in run.wrote}
    known = wrote | {step.node_id for run in runs for step in run.steps}
    return {id for id in {*schedule.promised, *wrote}
            if id in in_flow or id in known - told}


def any_day(path: str) -> str:
    """The same for two files whose names have the {date} or the {time} of
    their run in them, and are the same but for that."""
    return re.sub(r"\d{4}-\d\d-\d\d|\d\d-\d\d-\d\d", "?",
                  os.path.normcase(path))


def count_from(schedule: Schedule, now: Optional[datetime] = None) -> None:
    """Have it count as made now: Windows has only just been told, and doesn't
    make up for a time that passed until then."""
    schedule.made = ""
    save(schedule, now)


def check(schedule: Schedule, before: Optional[Schedule] = None) -> None:
    """ValueError, in words, when a schedule can't be kept as it is. `before`
    is how it lies there: what the flow makes of its values is asked only of
    others than those, or one whose flow has changed since couldn't even be
    paused."""
    from flograph import secrets
    if next_due(schedule.when, datetime.now()) is None:
        raise ValueError("Choose at least one day.")
    known, boxed = frozenset(), set()
    if schedule.values and (before is None or before.flow != schedule.flow
                            or before.values != schedule.values):
        from flograph.unattended import as_saved
        flow = as_saved(schedule.flow)
        known = secrets.spelt(secrets.of_a_run(flow, schedule.values))
        boxed = secrets.for_a_box(flow, schedule.values)
    for name, value in schedule.values.items():
        if (secrets.is_secret_value(name, value) or secrets.found_in(value)
                or name in boxed or secrets.hide(value, known) != value):
            raise ValueError(
                f"The value for {name} looks like a password or a key, and a "
                f"schedule is a file that anybody using your account can read. "
                f"Keep it in Tools > Secrets and refer to it in the flow.")
        if len(value.splitlines()) > 1:
            raise ValueError(f"The value for {name} has more than one line. A "
                             f"schedule can only pass on a single one.")


def remove(id: str) -> None:
    """Forget a schedule. The flow stays, and so do the records of its runs."""
    path_of(id).unlink(missing_ok=True)


def files() -> list[Path]:
    """The file of every schedule in this user folder."""
    return [path for path in folder().glob("*.json")
            if _ID.fullmatch(path.stem)]


def here() -> list[Schedule]:
    """Every schedule in this user folder, by name. One that belongs to another
    computer is among them (`is_here`), one that can't be read is not."""
    found = []
    for path in files():
        with suppress(ValueError):
            found.append(load(path))
    return sorted(found, key=lambda one: (one.name.casefold(), one.id))


def of_this_computer() -> dict[str, str]:
    """The names of the schedules that are this computer's, by id, whoever made
    them. One that is damaged may be, so it is among them. One that another
    program has open just now is not: the next look will tell."""
    found = {}
    for path in files():
        one = Schedule(path.stem, f"Schedule {path.stem}", When("daily", 0, 0))
        try:
            one = load(path, within=0.05)       # the window waits for it
        except Newer as exc:
            one = replace(one, flow=exc.flow, computer=exc.computer)
        except ValueError as exc:
            if isinstance(exc.__context__, OSError):
                continue
        if one.is_here or not one.computer:
            found[one.id] = one.name
    return found


def for_flow(path: str | os.PathLike) -> Optional[Schedule]:
    """This computer's schedule for the flow at `path`, or None. `Newer` if it
    has one that this flograph can't read."""
    def its(flow: str, computer: str) -> bool:
        return (os.path.normcase(flow) == os.path.normcase(
            os.path.abspath(path))
            and computer.lower() == this_computer().lower())

    for file in files():
        try:
            one = load(file)
        except Newer as exc:
            if its(exc.flow, exc.computer):
                raise
        except ValueError:
            continue
        else:
            if its(one.flow, one.computer):
                return one
    return None


# ----------------------------------------------------------- how it is doing

class Result(NamedTuple):
    """How a schedule is doing: which case it is, its colour, and a sentence."""

    #: worked | lost | not_made | nothing | failed | did_not_run | running
    #: | paused | not_yet | elsewhere
    kind: str
    light: str                      # green | amber | red | grey
    words: str


def result(schedule: Schedule, last_run, now: datetime,
           other_times: bool = False) -> Result:
    """The one rule for what the window shows. `last_run` is the last run of
    this schedule (`runlog.last(flow, schedule.id)`), or None. `other_times`
    when Windows goes by other times than these (`difference`): nobody here can
    tell what is late then.

    Never by the exit code alone: a flow whose only report waits below a step
    that is switched off ends with 0 and has made nothing. And never by what
    Windows says alone: it can't say that it was switched off itself."""
    if not schedule.is_here:
        return Result("elsewhere", "grey", f"Belongs to another computer, "
                                           f"{schedule.computer}.")
    if last_run is not None and last_run.outcome == "running":
        words = f"Running since {since_in_words(last_run.started, now)}"
        # Windows starts no second beside it
        late = None if schedule.paused or other_times else _missed(
            schedule, None, now)
        if late is None or last_run.started >= late - _EARLY:
            return Result("running", "grey", f"{words}.")
        return Result("running", "amber", f"{words}, so it was not started "
                                          f"again {moment_in_words(late, now)}.")
    if schedule.paused:
        return Result("paused", "grey", "Paused.")
    missed = None if other_times else _missed(schedule, last_run, now)
    if missed is not None:
        return Result("did_not_run", "red",
                      f"Did not run {moment_in_words(missed, now)}.")
    if last_run is None:
        due = None if other_times else next_due(schedule.when, now)
        first = f" The first time is {moment_in_words(due, now)}." if due else ""
        return Result("not_yet", "grey", f"Not run yet.{first}")
    return _how_it_went(last_run)


def _moment(iso: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(iso).replace(tzinfo=None)
    except ValueError:
        return None


def _missed(schedule: Schedule, last_run, now: datetime) -> Optional[datetime]:
    """The last time it was due, if nothing came of it."""
    due = last_due(schedule.when, now)
    if due is None or now.timestamp() - due.timestamp() < GRACE_S:
        return None                 # by timestamp: the clocks may have changed
    made = _moment(schedule.made)
    if made is None:                # nobody knows since when it is there
        return None
    if due <= made:                 # at that very time Windows takes the next
        return None
    if last_run is not None:
        # One that was still going at the time counts: Windows starts no second.
        if (last_run.ended or last_run.started) >= due - _EARLY:
            return None
    return due


def _how_it_went(run) -> Result:
    if run.outcome in ("failed", "stopped"):
        return Result("failed", "red", run.sentence or "Failed.")
    if run.outcome == "nothing":
        return Result("nothing", "red", "Made nothing.")
    if run.not_made:
        labels = [label or node_id for node_id, label in run.not_made]
        return Result("not_made", "amber", f"Not made: {', '.join(labels)}.")
    made = len({file.path for file in run.wrote})
    files = f", {made} file{'s' if made != 1 else ''}" if made else ""
    words = f"Worked{files}{_with_old(run)}."
    if run.lost or run.outcome == "amber":
        if steps := len({step.node_id for step in run.lost}):
            words += (f" {steps} steps" if steps > 1 else " A step"
                      ) + " left something out."
        return Result("lost", "amber", words)
    return Result("worked", "green", words)


def _with_old(run) -> str:
    """", with a saved result from 21 December": what a step that is frozen
    gave, though its settings or its file are other ones by now. Those of a
    file are what freezing is for, and still something to know."""
    behind = [one for one in run.saved if one.behind]
    old = behind or [one for one in run.saved if one.changed]
    if not old:
        return ""
    when, day = min((one.when for one in old if one.when), default=None), ""
    if when is not None:
        year = (f" {when.year}" if run.started
                and when.year != run.started.year else "")
        day = f" from {when.day} {MONTHS[when.month - 1]}{year}"
    if len(old) == 1:
        return (f", with a saved result{day}"
                + (" that belongs to other settings" if behind else ""))
    return (f", with {len(old)} saved results"
            + (" that belong to other settings" if behind else "")
            + (f", the oldest{day}" if day else ""))


# ------------------------------------------------- what starts it: the system

#: The folder in Windows Task Scheduler that flograph's tasks are in.
TASKS = "\\flograph"
_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
#: Windows takes no more for a program and for the folder it starts in
_LONGEST = 260

_TASK = """\
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="{ns}">
  <RegistrationInfo>
    <Date>{now}</Date>
    <Author>flograph</Author>
    <Source>flograph</Source>
    <Description>{about}</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <Enabled>true</Enabled>
      <StartBoundary>{first}</StartBoundary>
      {days}
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>{catch_up}</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>{enabled}</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>{wake}</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Priority>6</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{folder}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def task_name(schedule: Schedule) -> str:
    """The task's full name: the flow's, which is how somebody finds it in
    Task Scheduler, and the id, which is how flograph does."""
    return f"{TASKS}\\{schedule.name[:100].strip()} {schedule.id}"


def _days_xml(when: When) -> str:
    week = _week(when)
    if week is None:
        months = "".join(f"<{month} />" for month in MONTHS)
        return (f"<ScheduleByMonth><DaysOfMonth><Day>{when.day or 'Last'}</Day>"
                f"</DaysOfMonth><Months>{months}</Months></ScheduleByMonth>")
    if len(week) == 7:
        return ("<ScheduleByDay><DaysInterval>1</DaysInterval>"
                "</ScheduleByDay>")
    days = "".join(f"<{DAYS[i]} />" for i in week)
    return (f"<ScheduleByWeek><WeeksInterval>1</WeeksInterval>"
            f"<DaysOfWeek>{days}</DaysOfWeek></ScheduleByWeek>")


def task_xml(schedule: Schedule, launch: Launch, user: str,
             now: datetime) -> str:
    """The definition of the task, as Windows takes it. `launch` is
    `launch.run_launch(path_of(schedule.id))`, `user` is `DOMAIN\\name`.

    The settings are all written out, because Windows' own are a trap for a
    report: no start on battery, an end when the plug is pulled, no catching
    up, three days before it is stopped. The user is named, or Windows drops
    "only when signed in" without a word. The first time lies ahead: Windows
    may take one that has passed for a run it missed."""
    first = next_due(schedule.when, now)
    if first is None:
        raise ValueError("Choose at least one day.")
    program, *arguments = launch.argv
    arguments = subprocess.list2cmdline(arguments)
    for text in (program, launch.workdir or ""):
        if len(text) > _LONGEST:
            raise ValueError(f"Windows can't start a program whose path is "
                             f"longer than {_LONGEST} characters: {text}")
    if odd := re.search(r"%[^%]+%|\$\(", f"{program} {arguments}"):
        # its own marks for a variable and for a value handed over
        raise ValueError(f"Windows would put something else in place of "
                         f"{odd.group()} in this path: {program} {arguments}")
    said = {
        "now": now.isoformat(timespec="seconds"),
        "about": f"Runs the flow {schedule.flow}. Made by flograph: change it "
                 f"there, in Schedule.",
        "first": first.isoformat(timespec="seconds"), "user": user,
        "catch_up": _yes(schedule.catch_up), "wake": _yes(schedule.wake),
        "enabled": _yes(not schedule.paused), "command": program,
        "limit": (f"PT{schedule.limit_minutes + _WINDOWS_WAITS}M"
                  if schedule.limit_minutes else "PT0S"),   # which is none
        "arguments": arguments, "folder": launch.workdir or ""}
    return _TASK.format(ns=_NS, days=_days_xml(schedule.when), **{
        name: escape(str(value)) for name, value in said.items()})


def _yes(value: bool) -> str:
    return "true" if value else "false"


#: What Windows takes for a setting that isn't written down
_UNWRITTEN = {
    "MultipleInstancesPolicy": "IgnoreNew",
    "DisallowStartIfOnBatteries": "true", "StopIfGoingOnBatteries": "true",
    "AllowHardTerminate": "true", "StartWhenAvailable": "false",
    "RunOnlyIfNetworkAvailable": "false", "AllowStartOnDemand": "true",
    "Enabled": "true", "Hidden": "false", "RunOnlyIfIdle": "false",
    "WakeToRun": "false", "ExecutionTimeLimit": "PT72H", "Priority": "7",
}
_LENGTH = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?)?")


class Written(NamedTuple):
    """What a task's definition says, as far as flograph writes one."""

    when: Optional[When]            # None: something flograph doesn't write
    program: tuple[str, str, str]   # command, arguments, folder
    logon: str
    settings: dict[str, str]

    @property
    def enabled(self) -> bool:
        return self.settings["Enabled"] == "true"


def read_task(xml: str) -> Written:
    """The other way round from `task_xml`, for a task as Windows gives it.
    ValueError when that is nothing to be read."""
    try:
        # its encoding was true of a file, and is not of this text
        task = ElementTree.fromstring(xml.partition("?>")[2] or xml)
    except ElementTree.ParseError as exc:
        raise ValueError(f"The task can't be read: {exc}") from exc
    names = {"": _NS}

    def text(path: str) -> str:
        return task.findtext(path, "", names).strip()

    settings = {name: text(f"Settings/{name}") or unwritten
                for name, unwritten in _UNWRITTEN.items()}
    if length := _LENGTH.fullmatch(settings["ExecutionTimeLimit"]):
        days, hours, minutes = (int(part or 0) for part in length.groups())
        settings["ExecutionTimeLimit"] = str(
            (days * 24 + hours) * 60 + minutes)
    return Written(
        _when_in(task.findall("Triggers/*", names)),
        tuple(text(f"Actions/Exec/{name}") for name in
              ("Command", "Arguments", "WorkingDirectory")),
        text("Principals/Principal/LogonType"), settings)


def _when_in(triggers: list) -> Optional[When]:
    """The times one CalendarTrigger stands for, or None if they are not ones
    that flograph writes: someone has changed them in Task Scheduler."""
    if len(triggers) != 1:
        return None
    try:
        return _when_of(triggers[0])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None                 # a part of it isn't there


def _when_of(trigger) -> Optional[When]:
    def names(element) -> tuple[str, ...]:
        return tuple(child.tag.rpartition("}")[2] for child in element)

    said = dict(zip(names(trigger), trigger))
    kind = next((name for name in said if name.startswith("ScheduleBy")), "")
    first = re.fullmatch(r"[\d-]{10}T(\d\d):(\d\d):00", (
        said["StartBoundary"].text or "") if "StartBoundary" in said else "")
    if (first is None or set(said) - {"Enabled", "StartBoundary", kind}
            or "Enabled" in said and said["Enabled"].text != "true"):
        return None
    at = int(first[1]), int(first[2])
    parts = dict(zip(names(said[kind]), said[kind])) if kind else {}
    if kind == "ScheduleByDay" and parts["DaysInterval"].text == "1":
        return When("daily", *at)
    if kind == "ScheduleByWeek" and parts["WeeksInterval"].text == "1":
        return When("days", *at, days=tuple(
            DAYS.index(name) for name in names(parts["DaysOfWeek"])))
    if kind == "ScheduleByMonth" and len(parts["Months"]) == 12:
        days = [day.text for day in parts["DaysOfMonth"]]
        if days == ["Last"]:
            return When("monthly", *at, day=0)
        if len(days) == 1 and 1 <= int(days[0]) <= 28:
            return When("monthly", *at, day=int(days[0]))
    return None


def not_kept(sent: str, kept: str) -> list[str]:
    """What Windows holds other than it was told, by name. Not the user: it
    can give that back as a number."""
    sent, kept = read_task(sent), read_task(kept)
    wrong = [name for name, value in sent.settings.items()
             if kept.settings[name] != value]
    if not same_times(sent.when, kept.when):
        wrong.append("Triggers")
    if sent.program != kept.program:
        wrong.append("Actions")
    if sent.logon != kept.logon:
        wrong.append("LogonType")
    return wrong


#: The .py that a task starts, first in its arguments: see `launch`
_SCRIPT = re.compile(
    r'(?:-P )?(?:"([^"]+\.pyw?)"|([^ \t"]+\.pyw?))(?![^ \t])')


def _files_of(task: Written) -> list[str]:
    """The program that the task starts, and the .py that this one runs."""
    command, arguments, _folder = task.program
    script = _SCRIPT.match(arguments)
    return [command.strip('"'), *([script[1] or script[2]] if script else [])]


def starts(task: Written) -> str:
    """Which flograph the task starts, as somebody would look for it: the .py
    of a one-file build, or else the Python that it is installed in."""
    return _files_of(task)[-1]


def gone(task: Written) -> str:
    """The file that the task needs and that is no longer there, or "". One
    without its folder is for Windows to find."""
    return next((file for file in _files_of(task) if os.path.isabs(file)
                 and not os.path.lexists(file)), "")


#: Only a space or a tab puts it in quotes: another kind of space is in the path
_FOR = re.compile(r'--schedule (?:"([^"]+)"|([^ \t]+))')


def moved(task: Written) -> str:
    """The file of the schedule that a task starts a run for, if it isn't
    there: the folder that flograph keeps them in is another one now. "" if
    it is."""
    found = _FOR.search(task.program[1])
    path = found and (found[1] or found[2])
    return path if path and not os.path.isfile(path) else ""


class Difference(NamedTuple):
    """How the task in Windows is not the one flograph would make now."""

    kind: str                       # "times" | "switched" | "program"
    words: str


def difference(schedule: Schedule, launch: Launch,
               xml: str) -> Optional[Difference]:
    """What somebody has changed in Task Scheduler, or an update of flograph
    has left behind; None if nothing. For saying so: a task with other times
    than flograph's is the user's own doing, and is left alone until somebody
    saves the schedule."""
    task = read_task(xml)
    if task.enabled == schedule.paused:
        return Difference("switched", (
            "It is paused here, but switched on in Windows Task Scheduler."
            if schedule.paused else
            "It is switched off in Windows Task Scheduler."))
    if not same_times(task.when, schedule.when):
        to = task.when and often(task.when)
        return Difference("times", (
            f"Its times were changed in Windows Task Scheduler"
            f"{f', to {to[0].lower()}{to[1:]}' if to else ''}. They count until "
            f"you save the schedule again."))
    program, *arguments = launch.argv
    if task.program != (program, subprocess.list2cmdline(arguments),
                        launch.workdir or ""):
        return Difference("program", f"It starts another flograph than this "
                                     f"one: {task.program[0]} "
                                     f"{task.program[1]}")
    return None


def cron_line(schedule: Schedule, launch: Launch) -> str:
    """The line for `crontab -e` on Linux and macOS, where flograph makes no
    schedule itself. ValueError for the one thing cron can't say."""
    when = schedule.when
    week = _week(when)
    if week is None and not when.day:
        raise ValueError("cron has no way to say the last day of a month. "
                         "Choose a day from 1 to 28.")
    if week == ():
        raise ValueError("Choose at least one day.")
    if week is None or len(week) == 7:
        week = "*"
    elif week == tuple(range(5)):
        week = "1-5"
    else:                           # to cron Sunday is 0 and Monday 1
        week = ",".join(str(day) for day in sorted((i + 1) % 7 for i in week))
    month = str(when.day) if when.kind == "monthly" else "*"
    command = shlex.join(launch.argv).replace("%", "\\%")
    return f"{when.minute} {when.hour} {month} * {week} {command}"


#: What Windows' last result means. The rest are looked up in vain.
_RESULTS = {
    0: "It worked.",
    # these two are Python's own as well, when it can't start flograph
    1: "flograph itself could not start, or something failed.",
    2: "flograph did not start the flow, or its own files are no longer "
       "there.",
    0x41300: "It waits for its next time.",
    0x41301: "It is running.",
    0x41302: "It is switched off.",
    0x41303: "It has not run yet.",
    0x41304: "It has no next time.",
    0x41306: "It was ended before it was done.",
    0x41325: "It is about to start.",
    0x80041320: "It could not start: you were not signed in to Windows.",
    0x80041326: "It is switched off.",
    0x80070002: "It could not start: the program is no longer there.",
    0x80070003: "It could not start: the program is no longer there.",
    0x80070005: "It could not start: Windows does not allow it.",
    0x8007010B: "It could not start: the program's folder is no longer there.",
    0x800710E0: "It did not start: the last run was still going, or Windows "
                "was told not to.",
    0xC000013A: "It was ended before it was done.",
    0x40010004: "It was ended before it was done: Windows was shut down or "
                "you signed out.",
}


def windows_result_in_words(code: int) -> str:
    """What Windows gives as a task's last result, in a sentence."""
    code &= 0xFFFFFFFF              # it comes as a negative number too
    return _RESULTS.get(code) or (
        f"It did not end as it should. Windows gives the number 0x{code:08X}.")
