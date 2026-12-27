"""`ui.windows_tasks`: a schedule is put into Windows Task Scheduler, asked
about, paused, started and taken out.

No test reaches the real one. `FakeService` stands in for it, and is as
particular about the shape of a call as Qt's way to it is. Windows itself is
asked for two things: what it makes of a definition, which it reads in memory
and doesn't keep, and whether the same calls arrive at another of its objects,
one for files.
"""
import ctypes
import sys
import threading
from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest
from PySide6.QtCore import QDate, QDateTime, QThread, QTime

from flograph import schedules
from flograph.launch import Launch
from flograph.schedules import When, new, next_due
from flograph.ui import windows_tasks as wt

windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="asks Windows itself, which isn't here")

LAUNCH = Launch(argv=[r"C:\envs\my env\Scripts\pythonw.exe", "-P", "-m",
                      "flograph", "run", "--schedule", r"C:\x\3f2a91bc.json"],
                workdir=r"C:\envs\my env\Scripts", kind="module", note="")


# ------------------------------------------------------------- the stand-in

class FakeSignal:
    def __init__(self):
        self.heard_by = []

    def connect(self, listener, _type=None):
        self.heard_by.append(listener)


class FakeAx:
    """What Qt gives for one of Windows' objects. A call that fails answers
    None, and says why by the signal alone."""

    def __init__(self, **answers):
        self.exception = FakeSignal()
        self.answers = answers

    def isNull(self):
        return False

    def dynamicCall(self, name, args=()):
        assert isinstance(args, (list, tuple)), \
            "a single text is taken for a list of its letters"
        return self._answer(name, args)

    def querySubObject(self, name, *args):
        assert not any(isinstance(arg, (list, tuple)) for arg in args), \
            "a list arrives as the first argument"
        return self._answer(name, args)

    def _answer(self, name, args):
        assert name.count(",") + ("(" in name and "()" not in name) == len(args)
        answer = self.answers.get(name.partition("(")[0])
        try:
            return answer(*args) if callable(answer) else answer
        except OSError as exc:
            for listener in self.exception.heard_by:
                listener(exc.errno, "", exc.strerror, "")


def never():
    return QDateTime(QDate(1899, 12, 30), QTime(0, 0))


class FakeService:
    """Task Scheduler with nothing in it. `ways` changes how it behaves."""

    def __init__(self):
        self.folders, self.told, self.ways, self.gone = {}, [], {}, 0

    def ax(self):
        return FakeAx(Connect=lambda *_args: None, Connected=True,
                      ConnectedDomain="PC", ConnectedUser="ann",
                      GetFolder=self.folder)

    def folder(self, path):
        if path == "\\":
            return FakeAx(CreateFolder=self.make_folder)
        if path not in self.folders:
            raise OSError(-2147024894, "")
        held = self.folders[path]
        return FakeAx(
            RegisterTask=lambda *args: self.register(path, *args),
            GetTasks=lambda _flags: FakeAx(
                Count=len(held),
                Item=lambda number: self.task(path, list(held)[number - 1])),
            GetTask=lambda name: self.task(path, name),
            DeleteTask=lambda name, _flags: self.delete(path, name))

    def make_folder(self, name, rights):
        assert rights is None
        self.folders["\\" + name] = {}
        return self.folder("\\" + name)

    def next_run(self, held):
        """None that is switched off has a next time, itself or its trigger."""
        task = schedules.read_task(held["xml"])
        due = task.when and held["enabled"] and next_due(task.when,
                                                         datetime.now())
        return QDateTime(due) if due else never()

    def register(self, path, name, xml, flags, user, password, logon, rights):
        self.way("register")
        assert (flags, user, password, logon, rights) == (
            6, "PC\\ann", None, 3, None)
        if self.ways.get("deaf"):
            return FakeAx()
        self.folders[path][name] = {
            "xml": self.ways.get("twist", str)(xml),
            "enabled": "<Enabled>false</Enabled>" not in xml, "state": 3,
            "last": never(), "result": 0x41303, "missed": 0}
        return FakeAx()

    def task(self, path, name):
        held = self.folders[path][name]

        def enable(value):
            self.way("enable")
            if not self.ways.get("deaf"):
                held["enabled"] = value

        def run(value):
            self.way("run")
            assert value is None
            held["state"] = 4
            return FakeAx()

        def stop(_flags):
            held["state"] = 3

        return FakeAx(
            Name=name, Path=f"{path}\\{name}", Enabled=lambda: held["enabled"],
            State=lambda: held["state"], LastRunTime=lambda: held["last"],
            LastTaskResult=lambda: held["result"],
            NextRunTime=lambda: self.next_run(held),
            NumberOfMissedRuns=lambda: held["missed"], Xml=lambda: held["xml"],
            SetEnabled=enable, Run=run, Stop=stop)

    def delete(self, path, name):
        self.way("delete")
        del self.folders[path][name]

    def way(self, verb):
        self.told.append(verb)
        if refusal := self.ways.get(verb):
            raise OSError(*refusal)

    @property
    def names(self):
        return [name for held in self.folders.values() for name in held]


@pytest.fixture
def service(monkeypatch):
    """The stand-in in place of Windows, wherever the tests run."""
    fake = FakeService()

    def let_go(_ax):
        fake.gone += 1

    monkeypatch.delenv("FLOGRAPH_SCHEDULER")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wt, "_com", nullcontext)
    monkeypatch.setattr(wt, "_new_service", fake.ax)
    monkeypatch.setattr(wt, "_let_go", let_go)
    return fake


@pytest.fixture
def sales(tmp_path):
    return new(tmp_path / "Sales.flograph", When("weekdays", 7, 30))


# ------------------------------------------------------------- the guard

VERBS = {
    "tasks": lambda one: wt.tasks(),
    "put": lambda one: wt.put(one, LAUNCH),
    "pause": lambda one: wt.pause(one),
    "run_now": lambda one: wt.run_now(one),
    "stop": lambda one: wt.stop(one),
    "remove": lambda one: wt.remove(one.id),
}


def test_the_suite_runs_with_the_scheduler_switched_off(monkeypatch, sales):
    """conftest.py says so for every test there is."""
    reached = []
    monkeypatch.setattr(wt, "_com", lambda: reached.append("COM"))
    monkeypatch.setattr(wt, "_new_service", lambda: reached.append("service"))
    for verb in VERBS.values():
        with pytest.raises(wt.Refused, match="FLOGRAPH_SCHEDULER"):
            verb(sales)
    assert reached == []


def test_no_verb_is_left_out_above():
    public = {name for name, thing in vars(wt).items()
              if callable(thing) and not name.startswith("_")
              and getattr(thing, "__module__", "") == wt.__name__
              and not isinstance(thing, type)}
    assert public == {*VERBS, "ask", "see_out"}


def test_other_systems_have_none(service, sales, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    for verb in VERBS.values():
        with pytest.raises(wt.Refused, match="Only Windows"):
            verb(sales)
    assert service.told == []


# ------------------------------------------------------------------- put

def test_a_schedule_is_put_into_windows(service, sales):
    assert wt.tasks() == []                     # not even a folder
    task = wt.put(sales, LAUNCH)
    assert task.name == schedules.task_name(sales) == (
        rf"\flograph\Sales {sales.id}")
    assert (task.id, task.enabled, task.running) == (sales.id, True, False)
    assert (task.last_run, task.last_result) == (None, 0x41303)
    assert task.next_run == next_due(sales.when, datetime.now())
    assert schedules.difference(sales, LAUNCH, task.xml) is None
    assert r"<UserId>PC\ann</UserId>" in task.xml
    assert wt.tasks() == [task]
    assert service.gone == 3                    # each time, what it was given


def test_a_change_replaces_the_task(service, sales, tmp_path):
    wt.put(sales, LAUNCH)
    sales.when = When("monthly", 6, 0, day=0)
    wt.put(sales, LAUNCH)
    assert [schedules.read_task(task.xml).when for task in wt.tasks()] == [
        sales.when]
    # the flow has another name, and so has its task
    sales.flow = str(tmp_path / "Sales 2027.flograph")
    wt.put(sales, LAUNCH)
    assert service.names == [f"Sales 2027 {sales.id}"]


def test_another_schedule_is_left_alone(service, sales, tmp_path):
    other = new(tmp_path / "Sales.flograph", When("daily", 7, 30))
    wt.put(sales, LAUNCH)
    wt.put(other, LAUNCH)
    wt.remove(sales.id)
    assert service.names == [f"Sales {other.id}"]


def test_a_call_that_does_nothing_is_not_taken_for_done(service, sales):
    service.ways["deaf"] = True
    with pytest.raises(wt.Refused, match="has no task for it"):
        wt.put(sales, LAUNCH)


@pytest.mark.parametrize("old, new, name", [
    ("T07:30", "T08:30", "Triggers"),
    ("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", "",
     "StopIfGoingOnBatteries"),
    ("<LogonType>InteractiveToken</LogonType>", "", "LogonType")])
def test_what_windows_made_of_it_is_looked_at(service, sales, old, new, name):
    service.ways["twist"] = lambda xml: xml.replace(old, new)
    with pytest.raises(wt.Refused, match=rf"something else for: {name}\."):
        wt.put(sales, LAUNCH)


def test_what_windows_made_otherwise_is_taken_back(service, sales):
    """Or it runs every day, by a schedule that was never saved."""
    awake = sales.wake
    service.ways["twist"] = lambda xml: xml.replace(
        "<WakeToRun>true</WakeToRun>", "")
    sales.wake = True
    with pytest.raises(wt.Refused, match="WakeToRun") as refused:
        wt.put(sales, LAUNCH)
    assert wt.tasks() == [] and not refused.value.left
    # one that was there is again as it was
    sales.wake = awake
    before = wt.put(sales, LAUNCH)
    sales.wake, sales.when = True, When("daily", 9, 0)
    with pytest.raises(wt.Refused, match="WakeToRun"):
        wt.put(sales, LAUNCH)
    assert wt.tasks() == [before]


def test_what_cannot_be_taken_back_is_said(service, sales):
    service.ways.update(twist=lambda xml: xml.replace("T07:30", "T08:30"),
                        delete=(-2147024891, "Access is denied."))
    with pytest.raises(wt.Refused, match="Triggers.* could not be taken back"
                       ) as refused:
        wt.put(sales, LAUNCH)
    assert refused.value.left and len(wt.tasks()) == 1


def test_windows_own_reason_is_given(service, sales):
    service.ways["register"] = (-2147216616, "(13,42):DaysInterval:400")
    with pytest.raises(wt.Refused) as refused:
        wt.put(sales, LAUNCH)
    assert str(refused.value) == (
        "Windows refused: (13,42):DaysInterval:400 (0x80041318)")
    assert refused.value.code == 0x80041318
    assert service.gone == 1                    # let go of all the same


@windows_only
@pytest.mark.parametrize("nothing", ["", "<no description>"])
def test_or_its_words_for_the_number(service, sales, nothing):
    service.ways["register"] = (-2147024891, nothing)
    with pytest.raises(wt.Refused, match=r"refused: \S.*\S \(0x80070005\)$"
                       ) as refused:
        wt.put(sales, LAUNCH)
    assert "description" not in str(refused.value)


def test_no_reason_at_all(service, sales, monkeypatch):
    """Other systems have no words for Windows' numbers, and run this too."""
    monkeypatch.delattr(ctypes, "FormatError", raising=False)
    service.ways["register"] = (-2147024891, "")
    with pytest.raises(wt.Refused, match=r"gives no reason \(0x80070005\)"):
        wt.put(sales, LAUNCH)


def test_what_a_schedule_cannot_be_is_said_before_windows_is_asked(
        service, sales):
    sales.when = When("days", 7, 30)
    with pytest.raises(ValueError, match="at least one day"):
        wt.put(sales, LAUNCH)
    assert service.told == [] and service.folders == {}


# ------------------------------------------------------------- the other verbs

def test_pause_and_on_again(service, sales):
    wt.put(sales, LAUNCH)
    held = service.folders[schedules.TASKS][f"Sales {sales.id}"]
    held["xml"] = schedules.task_xml(sales, LAUNCH, "PC\\ann",
                                     datetime(2024, 1, 1))
    assert not wt.pause(sales).enabled
    # on again, the first time Windows goes by lies ahead
    task = wt.pause(sales, False, LAUNCH)
    assert task.enabled
    assert next_due(sales.when, datetime.now()).isoformat() in task.xml


def test_times_set_in_task_scheduler_stay(service, sales):
    """On again as well: they are the user's own."""
    wt.put(sales, LAUNCH)
    held = service.folders[schedules.TASKS][f"Sales {sales.id}"]
    held["xml"] = held["xml"].replace("T07:30", "T11:15")
    wt.pause(sales)
    assert "T11:15" in wt.pause(sales, False, LAUNCH).xml
    assert service.told.count("register") == 1


def test_a_trigger_that_is_switched_off_comes_on_again(service, sales):
    """The task itself is on then, and never starts."""
    wt.put(sales, LAUNCH)
    held = service.folders[schedules.TASKS][f"Sales {sales.id}"]
    held["xml"] = held["xml"].replace("<Enabled>true", "<Enabled>false", 1)
    task, = wt.tasks()
    assert task.enabled and task.next_run is None
    assert wt.pause(sales, False, LAUNCH).next_run is not None


def test_a_pause_that_windows_ignores(service, sales):
    wt.put(sales, LAUNCH)
    service.ways["deaf"] = True
    with pytest.raises(wt.Refused, match="left it switched on"):
        wt.pause(sales)


def test_run_now_and_stop(service, sales):
    wt.put(sales, LAUNCH)
    wt.run_now(sales)
    assert [task.running for task in wt.tasks()] == [True]
    wt.stop(sales)
    assert [task.running for task in wt.tasks()] == [False]


def test_what_is_no_longer_in_windows(service, sales):
    for verb in ("pause", "run_now", "stop"):
        with pytest.raises(wt.Refused, match="no task for this schedule"):
            VERBS[verb](sales)
    wt.remove(sales.id)             # is what was wanted
    wt.put(sales, LAUNCH)
    wt.remove(sales.id)
    assert wt.tasks() == []


def test_a_task_that_will_not_go(service, sales, monkeypatch):
    wt.put(sales, LAUNCH)
    monkeypatch.setattr(service, "delete", lambda *_args: None)
    with pytest.raises(wt.Refused, match="still has the task"):
        wt.remove(sales.id)


def test_what_is_told_of_a_task(service, sales):
    wt.put(sales, LAUNCH)
    held = service.folders[schedules.TASKS]
    held[f"Sales {sales.id}"].update(
        last=QDateTime(QDate(2026, 12, 28), QTime(7, 30, 1)),
        result=-2147024894, missed=2)
    # one that somebody has put beside it is not flograph's
    held["Mine"] = dict(held[f"Sales {sales.id}"])
    task, = wt.tasks()
    assert task.last_run == datetime(2026, 12, 28, 7, 30, 1)
    assert (task.last_result, task.missed) == (0x80070002, 2)


def test_never_is_not_a_date():
    for year in (1899, 1999):
        assert wt._moment(QDateTime(QDate(year, 11, 30), QTime(0, 0))) is None
    assert wt._moment(None) is None


# -------------------------------------------------------------- off the window

def test_the_window_does_not_wait(qtbot):
    here, answers, seen = QThread.currentThread(), [], []
    hold = threading.Event()

    def slow(value):
        seen.append(threading.current_thread() is threading.main_thread())
        hold.wait(30)
        return value

    def fails(exc):
        raise exc

    def done(*answer):
        answers.append((*answer, QThread.currentThread() is here))

    wt.ask(done, slow, 7)
    wt.ask(done, fails, wt.Refused("Windows refused: no."))
    wt.ask(done, fails, ValueError("Choose at least one day."))
    wt.ask(done, fails, ZeroDivisionError("oh"))
    assert answers == []
    hold.set()
    qtbot.waitUntil(lambda: len(answers) == 4, timeout=30000)
    assert seen == [False]
    # one after the other, and each answer on the thread that asked
    assert answers == [
        (7, "", True), (None, "Windows refused: no.", True),
        (None, "Choose at least one day.", True),
        (None, "ZeroDivisionError: oh", True)]
    assert not wt._waiting


# ------------------------------------------------------------- Windows itself

def on_a_thread(work):
    """As `ask` does it: Qt has started COM for no thread but its own."""
    answers = []

    def run():
        try:
            with wt._com():
                answers.append(work())
        except Exception as exc:
            answers.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if isinstance(answers[0], Exception):
        raise answers[0]
    return answers[0]


@windows_only
@pytest.mark.parametrize("when, limit", [
    (When("daily", 7, 30), 240), (When("weekdays", 7, 30), 0),
    (When("days", 18, 5, (0, 3)), 1), (When("monthly", 6, 0, day=15), 6000),
    (When("monthly", 6, 0, day=0), 240)])
def test_windows_takes_the_definition(qapp, tmp_path, when, limit):
    """In memory: a new definition is filled in and read back, and never handed
    to Windows for keeping."""
    one = new(tmp_path / "Sales (R&D) 100% Größe.flograph", when, wake=True,
              limit_minutes=limit)
    launch = Launch(**{**vars(LAUNCH), "argv": [
        *LAUNCH.argv[:-1], "C:\\R&D 'x' ^ é日本\\3f2a91bc.json"]})
    xml = schedules.task_xml(one, launch, "PC\\ann", datetime.now())

    def work():
        ax = wt._new_service()
        try:
            service = wt._Com(ax)
            service.call("Connect(QVariant,QVariant,QVariant,QVariant)",
                         None, None, None, None)
            definition = service.child("NewTask(uint)", 0)
            definition._ax.setProperty("XmlText", xml)
            read = definition.get("XmlText")
            definition._ax.setProperty("XmlText", xml.replace(
                "<Priority>6<", "<Priority>66<"))
            with pytest.raises(wt.Refused, match="Priority.*0x80041318"):
                definition.get("XmlText")
            return read
        finally:
            wt._let_go(ax)

    read = on_a_thread(work)
    assert schedules.not_kept(xml, read) == []
    assert schedules.difference(one, launch, read) is None


@windows_only
def test_the_arguments_of_a_call_arrive(qapp, tmp_path):
    """On an object of Windows' that is about files, with the same shapes of
    call: several arguments, numbers for a named choice, None for one left out,
    a single text, a date, a refusal."""
    file = tmp_path / "x.txt"
    file.write_text("hello")

    def work():
        ax = wt.QAxObject("Scripting.FileSystemObject")
        if ax.isNull():
            pytest.skip("this Windows is without its scripting objects")
        try:
            files = wt._Com(ax)
            opened = files.child("OpenTextFile(QString,int,QVariant,QVariant)",
                                 str(file), 1, None, None)
            text = opened.call("ReadAll()")
            opened.call("Close()")
            when = files.child("GetFile(QString)", str(file)).get(
                "DateLastModified")
            files.call("DeleteFile(QString,bool)", str(file), True)
            with pytest.raises(wt.Refused):
                files.child("GetFile(QString)", str(file))
            with pytest.raises(wt.Refused, match="no answer to NoSuchThing"):
                files.child("NoSuchThing(int)", 1)
            return text, wt._moment(when), files.call("FileExists(QString)",
                                                      str(file))
        finally:
            wt._let_go(ax)

    text, when, there = on_a_thread(work)
    assert (text, there) == ("hello", False)
    assert abs(datetime.now() - when) < timedelta(minutes=5)
