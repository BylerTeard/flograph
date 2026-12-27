"""`flograph.schedules`: when a flow runs by itself, the file that says so, how
it is doing, and what Windows and cron are handed for it.

Nothing here reaches Windows Task Scheduler. What Windows itself makes of the
definition, and the calls that hand it over, are in test_windows_tasks.py.
"""
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from flograph import schedules
from flograph.core import container
from flograph.launch import Launch
from flograph.schedules import (
    Schedule, When, counts_on, cron_line, difference, for_flow, here, in_words,
    last_due, load, new, next_due, not_kept, often, read_task, remove, result, save,
    task_name, task_xml, windows_result_in_words)

NOW = datetime(2026, 12, 26, 14, 5)         # a Saturday
DAILY = When("daily", 7, 30)
WEEKDAYS = When("weekdays", 7, 30)


@pytest.fixture(autouse=True)
def user_folder(tmp_path, monkeypatch):
    folder = tmp_path / "user"
    monkeypatch.setenv("FLOGRAPH_USER_DIR", str(folder))
    return folder


def a_schedule(when=WEEKDAYS, flow="Sales.flograph", **rest) -> Schedule:
    return new(flow, when, **rest)


# --------------------------------------------------------------------- dates

@pytest.mark.parametrize("when, now, expected", [
    (DAILY, NOW, "2026-12-27 07:30"),
    (When("daily", 18, 0), NOW, "2026-12-26 18:00"),
    (WEEKDAYS, NOW, "2026-12-28 07:30"),
    (When("days", 7, 30, (5,)), NOW, "2027-01-02 07:30"),   # today, but later
    (When("days", 7, 30, (0, 2, 4)), NOW, "2026-12-28 07:30"),
    # over the end of the year
    (When("monthly", 7, 30, day=1), NOW, "2027-01-01 07:30"),
    (When("monthly", 7, 30, day=26), NOW, "2027-01-26 07:30"),
    (When("monthly", 7, 30, day=0), NOW, "2026-12-31 07:30"),
    # the last day of a February, with and without a 29th
    (When("monthly", 7, 30, day=0), datetime(2027, 2, 1), "2027-02-28 07:30"),
    (When("monthly", 7, 30, day=0), datetime(2028, 2, 28, 9), "2028-02-29 07:30"),
    (When("monthly", 7, 30, day=0), datetime(2027, 1, 31, 9), "2027-02-28 07:30"),
    # on the minute it is due, the next one is another day
    (DAILY, datetime(2026, 12, 28, 7, 30), "2026-12-29 07:30"),
])
def test_the_next_time(when, now, expected):
    assert next_due(when, now) == datetime.fromisoformat(expected)


@pytest.mark.parametrize("when, now, expected", [
    (DAILY, NOW, "2026-12-26 07:30"),
    (When("daily", 18, 0), NOW, "2026-12-25 18:00"),
    (WEEKDAYS, NOW, "2026-12-25 07:30"),
    (When("days", 18, 0, (5,)), NOW, "2026-12-19 18:00"),
    (When("monthly", 7, 30, day=28), NOW, "2026-11-28 07:30"),
    (When("monthly", 7, 30, day=0), datetime(2027, 3, 30), "2027-02-28 07:30"),
    (When("monthly", 7, 30, day=1), datetime(2027, 1, 1, 7), "2026-12-01 07:30"),
    (DAILY, datetime(2026, 12, 28, 7, 30), "2026-12-28 07:30"),
])
def test_the_last_time(when, now, expected):
    assert last_due(when, now) == datetime.fromisoformat(expected)


def test_every_day_of_two_years_has_one_next_and_one_last_time():
    """Whatever the day is, both are found, and nothing lies between them."""
    kinds = [DAILY, WEEKDAYS, When("days", 7, 30, (6,)),
             *(When("monthly", 7, 30, day=day) for day in (0, 1, 28))]
    for when in kinds:
        for day in range(731):
            now = datetime(2027, 1, 1, 12) + timedelta(days=day)
            before, after = last_due(when, now), next_due(when, now)
            assert before <= now < after
            assert next_due(when, before) == after


def test_no_day_is_ticked():
    nothing = When("days", 7, 30)
    assert next_due(nothing, NOW) is None and last_due(nothing, NOW) is None
    assert in_words(nothing, NOW) == "Choose at least one day."
    assert often(nothing) == ""


@pytest.mark.parametrize("wrong", [
    ("hourly", 7, 30), ("daily", 24, 0), ("daily", 7, 60),
    ("days", 7, 30, (7,)), ("monthly", 7, 30, (), 31)])
def test_times_that_there_are_not(wrong):
    with pytest.raises(ValueError):
        When(*wrong)


# --------------------------------------------------------------------- words

@pytest.mark.parametrize("when, words", [
    (DAILY, "Every day at 07:30, next tomorrow."),
    (When("daily", 18, 0), "Every day at 18:00, next today."),
    (WEEKDAYS, "Every weekday at 07:30, next on Monday 28 December."),
    (When("days", 7, 30, (0,)),
     "Every Monday at 07:30, next on Monday 28 December."),
    (When("days", 7, 30, (4, 0, 2)),
     "Every Monday, Wednesday and Friday at 07:30, next on Monday 28 "
     "December."),
    # ticked one by one it is the same
    (When("days", 7, 30, (0, 1, 2, 3, 4)),
     "Every weekday at 07:30, next on Monday 28 December."),
    (When("days", 7, 30, tuple(range(7))), "Every day at 07:30, next tomorrow."),
    (When("monthly", 7, 5, day=1),
     "On the 1st of every month at 07:05, next on Friday 1 January 2027."),
    (When("monthly", 7, 30, day=22),
     "On the 22nd of every month at 07:30, next on Friday 22 January 2027."),
    (When("monthly", 7, 30, day=13),
     "On the 13th of every month at 07:30, next on Wednesday 13 January 2027."),
    (When("monthly", 7, 30, day=0),
     "On the last day of every month at 07:30, next on Thursday 31 December."),
])
def test_in_words(when, words):
    assert in_words(when, NOW) == words


# --------------------------------------------------------------------- files

def test_a_schedule_comes_back_as_it_was_saved(user_folder):
    one = a_schedule(When("days", 6, 45, (2, 0)), "Größe & co.flograph",
                     values={"region": "Nørrebro"}, promised=["n1"], wake=True,
                     catch_up=False, note=False, limit_minutes=30,
                     promised_at="2026-12-26T14:04:59",
                     reports={"n1": r"C:\reports\Nørrebro.pdf"})
    path = save(one, NOW)
    assert path == user_folder / "schedules" / f"{one.id}.json"
    assert load(path) == one
    assert one.made == "2026-12-26T14:05:00"
    assert Path(one.flow).is_absolute() and one.name == "Größe & co"
    assert one.is_here
    # nothing half written is left lying about
    assert [file.name for file in path.parent.iterdir()] == [path.name]


def test_the_ones_that_are_here(tmp_path):
    first = a_schedule(flow="b.flograph")
    second = a_schedule(flow="A.flograph")
    away = a_schedule(flow="b.flograph")
    away.computer = "SOMEWHERE-ELSE"
    for one in (first, second, away):
        save(one, NOW)
    schedules.path_of("00000000").write_text("{ half a fi", encoding="utf-8")
    (schedules.folder() / "notes.json").write_text("{}", encoding="utf-8")
    assert {one.id for one in here()} == {first.id, second.id, away.id}
    assert here()[0] == second
    # another computer's is not this flow's schedule here
    assert for_flow("b.flograph") == first
    assert for_flow(tmp_path / "b.flograph") is None
    remove(first.id)
    assert for_flow("b.flograph") is None
    remove(first.id)        # and gone is gone


def test_what_cannot_be_read_is_said_in_words(tmp_path):
    with pytest.raises(ValueError, match="There is no schedule at"):
        load(tmp_path / "00000000.json")
    for number, text in enumerate(
            ["{ half a fi", "[]", "{}", '{"flow": "a", "when": 7}',
             '{"flow": "a", "when": {"kind": "daily", "hour": 9, "minute": 0},'
             ' "made": null}',
             '{"flow": "a", "when": {"kind": "daily", "hour": 9, "minute": 0},'
             ' "computer": null}',
             '{"flow": "a", "when": {"kind": "daily", "hour": 99, "minute": 0}}',
             '{"flow": "a", "when": {"kind": "daily", "hour": 7.5, "minute": 0}'
             '}',
             '{"flow": "a", "when": {"kind": "daily", "hour": 9, "minute": 0},'
             ' "limit_minutes": Infinity}'
             ]):
        path = tmp_path / f"0000000{number}.json"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match="is damaged"):
            load(path)


def test_a_file_that_is_being_saved_is_not_damaged(monkeypatch):
    """Windows lets nobody open it while the new one takes its place."""
    one = a_schedule()
    path, refusals = save(one, NOW), [1, 1, 1]

    def refusing(name, *args):
        if refusals:
            refusals.pop()
            raise PermissionError(13, "Permission denied")
        return open(name, *args)
    monkeypatch.setattr(container, "open", refusing, raising=False)
    monkeypatch.setattr(container, "_READERS_BLOCK_SWAP", True)
    assert load(path) == one and refusals == []
    refusals += [1] * 10_000        # for good
    began = time.monotonic()
    with pytest.raises(ValueError, match="can't be read"):
        load(path)
    assert time.monotonic() - began < 5


def test_a_file_of_a_later_flograph_can_be_read():
    path = save(a_schedule(), NOW)
    kept = json.loads(path.read_text(encoding="utf-8"))
    del kept["wake"], kept["limit_minutes"], kept["reports"]
    path.write_text(json.dumps({**kept, "every_minutes": 5}), encoding="utf-8")
    assert (load(path).wake, load(path).limit_minutes) == (False, 240)
    assert load(path).reports == {}


def test_a_file_that_only_a_later_flograph_understands():
    """Its settings are not thrown away, and it isn't called damaged."""
    one = a_schedule()
    path = save(one, NOW)
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept["format"] == schedules.FORMAT
    later = json.dumps({**kept, "format": schedules.FORMAT + 1,
                        "when": {"every_minutes": 15}})
    path.write_text(later, encoding="utf-8")
    for ask in (lambda: load(path), lambda: save(one, NOW),
                lambda: for_flow(one.flow)):
        with pytest.raises(schedules.Newer, match="by a newer flograph") as told:
            ask()
        assert told.value.flow == one.flow
    assert path.read_text(encoding="utf-8") == later
    assert here() == [] and schedules.files() == [path]


def test_an_id_is_no_way_out_of_the_folder():
    for id in ("../evil", "", "3f2a91bc.json", "3F2A91BC"):
        with pytest.raises(ValueError):
            remove(id)


@pytest.mark.parametrize("name, value", [
    ("password", "hunter2"), ("api_key", "sk-made-up-0123456789abcdef0123"),
    ("database", "postgresql://bob:madeup77x@db.example/sales")])
def test_a_password_is_not_kept_in_a_schedule(name, value):
    one = a_schedule(values={name: value})
    with pytest.raises(ValueError, match="Tools > Secrets") as refused:
        save(one, NOW)
    assert value not in str(refused.value)
    assert here() == []


def test_nor_what_the_flow_has_in_place_of_one(tmp_path, user_folder):
    """The names say nothing. One goes into a password box, one into the
    address where a key does, one is what the secrets file has, and one has a
    password in the middle of it."""
    user_folder.mkdir()
    (user_folder / ".env").write_text("SHOP_PASSWORD=madeup-Kettle-73q\n")
    flow = tmp_path / "Sales.flograph"
    flow.write_text(json.dumps({"graph": {"nodes": [
        {"id": "a", "type": "flograph.connect.http_request", "params": {
            "auth_pass": "${login}", "url": "https://x.test/?token=${say}"}}]}}))
    good = a_schedule(flow=str(flow), values={"region": "North"})
    save(good, NOW)
    for name, value in [
            ("login", "invoices"), ("say", "madeup-Horse-41z"),
            ("note", "madeup-Kettle-73q"),
            ("shop", "Server=db;UID=sa;PWD=madeup-Horse-41z;x=1")]:
        with pytest.raises(ValueError, match=f"The value for {name} looks "
                                             f"like a password"):
            save(replace(good, values={**good.values, name: value}), NOW)
    assert load(schedules.path_of(good.id)).values == {"region": "North"}
    save(replace(good, values={"login": "", "say": "${env:SHOP_PASSWORD}"}),
         NOW)


def test_one_can_be_paused_whatever_the_flow_has_become(tmp_path):
    """Its value goes into a password box since. That it stands in the file
    already is no reason to go on running."""
    flow = tmp_path / "Sales.flograph"
    one = a_schedule(flow=str(flow), values={"login": "invoices"})
    save(one, NOW)
    flow.write_text(json.dumps({"graph": {"nodes": [
        {"id": "a", "type": "flograph.connect.http_request", "params": {
            "auth_pass": "${login}"}}]}}))
    save(replace(one, paused=True), NOW)
    assert load(schedules.path_of(one.id)).paused


def test_ordinary_values_are_kept_and_a_line_break_is_not():
    save(a_schedule(values={"month": "2026-12", "customer_key": "A12",
                            "site": "https://example.org/?q=1"}), NOW)
    with pytest.raises(ValueError, match="more than one line"):
        save(a_schedule(values={"region": "North\nSouth"}), NOW)
    with pytest.raises(ValueError, match="at least one day"):
        save(a_schedule(When("days", 7, 30)), NOW)


def test_the_name_of_the_computer_does_not_depend_on_the_network(monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "Anns-Mac.local")
    one = a_schedule()
    monkeypatch.setattr("socket.gethostname", lambda: "anns-mac.home.example")
    assert one.is_here
    monkeypatch.setattr("socket.gethostname", lambda: "BOBS-PC")
    assert not one.is_here


class TestUserFolder:
    """A task starts with no FLOGRAPH_USER_DIR, whoever made it."""

    def test_one_of_its_own_is_taken(self, tmp_path, monkeypatch):
        path = save(a_schedule(), NOW)
        monkeypatch.setenv("FLOGRAPH_USER_DIR", str(tmp_path / "other"))
        schedules.use_folder_of(path)
        assert schedules.folder() == path.parent

    @pytest.mark.skipif(sys.platform != "win32", reason=(
        "the standard folder is found by APPDATA on Windows alone"))
    def test_the_standard_one_is_left_as_it_is(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FLOGRAPH_USER_DIR")
        monkeypatch.setenv("APPDATA", str(tmp_path))
        schedules.use_folder_of(tmp_path / "flograph/schedules/00000000.json")
        assert "FLOGRAPH_USER_DIR" not in os.environ


# -------------------------------------------------------------- how it is doing

def a_run(outcome="worked", started=datetime(2026, 12, 25, 7, 30, 4), **rest):
    """The last run, as `runlog.last` gives it."""
    said = dict(started=started, ended=started and started + timedelta(minutes=2),
                sentence="", wrote=[], lost=[], saved=[], not_made=[],
                steps=[])
    return SimpleNamespace(outcome=outcome, **{**said, **rest})


def entry(node_id="n1", path=""):
    return SimpleNamespace(node_id=node_id, label=node_id, path=path)


def kept(when="2026-12-21", changed=False, behind=False):
    """A saved result that a run used."""
    return SimpleNamespace(when=when and datetime.fromisoformat(when),
                           changed=changed, behind=behind)


def made_long_ago(when=WEEKDAYS, **rest) -> Schedule:
    one = a_schedule(when, **rest)
    one.made = "2026-12-01T10:00:00"
    return one


@pytest.mark.parametrize("run, expected", [
    (a_run(), ("worked", "green", "Worked.")),
    (a_run(wrote=[entry(path="a.pdf")]), ("worked", "green", "Worked, 1 file.")),
    (a_run(wrote=[entry(path="a.pdf"), entry("n2", "a.pdf"),
                  entry("n2", "b.csv")]),
     ("worked", "green", "Worked, 2 files.")),
    (a_run("amber", lost=[entry(), entry()]),
     ("lost", "amber", "Worked. A step left something out.")),
    (a_run("amber", lost=[entry(), entry("n2")], wrote=[entry(path="a")]),
     ("lost", "amber", "Worked, 1 file. 2 steps left something out.")),
    (a_run("amber", not_made=[("n1", "Save weekly sales"), ("n2", "")],
           lost=[entry()]),
     ("not_made", "amber", "Not made: Save weekly sales, n2.")),
    # a frozen step goes on using its result, as it is meant to
    (a_run(saved=[kept()]), ("worked", "green", "Worked.")),
    (a_run(saved=[kept(changed=True), kept("2026-12-01")],
           wrote=[entry(path="a")]), (
        "worked", "green",
        "Worked, 1 file, with a saved result from 21 December.")),
    (a_run(saved=[kept(changed=True), kept("2025-11-30", changed=True)]), (
        "worked", "green",
        "Worked, with 2 saved results, the oldest from 30 November 2025.")),
    (a_run("amber", saved=[kept(behind=True), kept("", behind=True)]), (
        "lost", "amber", "Worked, with 2 saved results that belong to other "
        "settings, the oldest from 21 December.")),
    (a_run("amber", saved=[kept(changed=True), kept("", behind=True)]), (
        "lost", "amber",
        "Worked, with a saved result that belongs to other settings.")),
    (a_run("amber", saved=[kept(behind=True)], lost=[entry()]), (
        "lost", "amber", "Worked, with a saved result from 21 December that "
        "belongs to other settings. A step left something out.")),
    (a_run("nothing", not_made=[("n1", "Save weekly sales")]),
     ("nothing", "red", "Made nothing.")),
    (a_run("failed", sentence="The step Total stopped."),
     ("failed", "red", "The step Total stopped.")),
    (a_run("stopped", sentence="flograph stopped in the middle.", ended=None),
     ("failed", "red", "flograph stopped in the middle.")),
])
def test_how_the_last_run_went(run, expected):
    assert result(made_long_ago(), run, NOW) == expected


def test_a_run_that_is_going_on():
    run = a_run("running", datetime(2026, 12, 26, 14, 0), ended=None)
    assert result(made_long_ago(paused=True), run, NOW) == (
        "running", "grey", "Running since 14:00.")


@pytest.mark.parametrize("began, now, words", [
    ("2026-12-26 07:30", "2026-12-27 06:00", "yesterday at 07:30."),
    ("2026-12-23 07:29", "2026-12-23 23:00", "07:29."),
    # its own time, and Windows gets its twenty minutes the day after
    ("2026-12-26 07:29:30", "2026-12-27 07:49", "yesterday at 07:29."),
    ("2026-12-26 07:30", "2026-12-27 07:50", "yesterday at 07:30, so it was "
     "not started again today at 07:30."),
    ("2026-12-24 01:40", "2026-12-27 06:00", "Thursday 24 December at 01:40, "
     "so it was not started again yesterday at 07:30."),
])
def test_a_run_that_does_not_end(began, now, words):
    run = a_run("running", datetime.fromisoformat(began), ended=None)
    now, light = datetime.fromisoformat(now), (
        "amber" if "again" in words else "grey")
    one = made_long_ago(DAILY)
    assert result(one, run, now) == ("running", light, f"Running since {words}")
    # with other times in Windows, or none, nobody can say so
    for rest in ({"other_times": True}, {}):
        assert result(one if rest else made_long_ago(DAILY, paused=True), run,
                      now, **rest).light == "grey"


def test_nothing_is_missed_by_one_that_is_paused_or_elsewhere():
    assert result(made_long_ago(DAILY, paused=True), None, NOW).kind == "paused"
    away = made_long_ago(DAILY)
    away.computer = "ANNS-PC"
    assert result(away, None, NOW) == (
        "elsewhere", "grey", "Belongs to another computer, ANNS-PC.")


class TestDidNotRun:

    def test_the_last_time_has_passed_and_there_is_no_run(self):
        assert result(made_long_ago(DAILY), None, NOW) == (
            "did_not_run", "red", "Did not run today at 07:30.")
        # the run there is was another day's, however well it went
        assert result(made_long_ago(DAILY), a_run(), NOW).kind == "did_not_run"

    def test_it_gets_twenty_minutes(self):
        due = datetime(2026, 12, 28, 7, 30)
        one, before = made_long_ago(), a_run()
        assert result(one, before, due + timedelta(minutes=19)).kind == "worked"
        assert result(one, before, due + timedelta(minutes=20)).words == (
            "Did not run today at 07:30.")

    def test_a_late_run_counts_and_so_does_one_that_was_going_on(self):
        one = made_long_ago(DAILY)
        late = a_run(started=datetime(2026, 12, 26, 9, 12))
        long = a_run(started=datetime(2026, 12, 25, 23, 0),
                     ended=datetime(2026, 12, 26, 8, 0))
        # the clock was put right after it had started
        early = a_run(started=datetime(2026, 12, 26, 7, 29, 40), ended=None)
        for run in (late, long, early):
            assert result(one, run, NOW).kind == "worked"

    def test_nothing_before_it_was_made_counts(self):
        one = a_schedule(DAILY)
        save(one, NOW)              # at 14:05, for 07:30
        assert result(one, None, NOW) == (
            "not_yet", "grey",
            "Not run yet. The first time is tomorrow at 07:30.")
        assert result(one, None, NOW + timedelta(days=1)).kind == "did_not_run"

    @pytest.mark.parametrize("past", [0, 1, 500_000])
    def test_one_that_is_made_in_the_minute_it_is_set_to(self, past):
        """As one does to try it out. Windows takes the next day then."""
        now = datetime(2026, 12, 28, 7, 30, 0, past)
        one = a_schedule(DAILY)
        save(one, now)
        one = load(schedules.path_of(one.id))
        assert result(one, None, now + timedelta(minutes=21)) == (
            "not_yet", "grey",
            "Not run yet. The first time is tomorrow at 07:30.")

    def test_one_that_was_in_windows_a_moment_after_its_time(self):
        due = datetime(2026, 12, 28, 7, 30)
        one = a_schedule(DAILY, values={"region": "South"})
        save(one, due - timedelta(milliseconds=200))
        schedules.count_from(one, due + timedelta(milliseconds=300))
        kept = load(schedules.path_of(one.id))
        assert kept == one and kept.values == {"region": "South"}
        assert result(kept, None, due + timedelta(minutes=21)).kind == "not_yet"

    def test_another_pc_starts_it_afresh(self, monkeypatch):
        one = a_schedule(DAILY)
        save(one, NOW - timedelta(days=9))
        monkeypatch.setattr(schedules, "this_computer", lambda: "NEW-NAME")
        one.computer = "NEW-NAME"
        save(one, NOW)
        assert result(one, None, NOW).kind == "not_yet"

    def test_another_time_or_a_pause_starts_it_afresh(self):
        one = a_schedule(DAILY)
        save(one, NOW - timedelta(days=9))
        one.when = When("daily", 9, 0)
        save(one, NOW)
        assert result(one, None, NOW).kind == "not_yet"
        one.paused = True
        save(one, NOW + timedelta(days=1))
        one.paused = False
        save(one, NOW + timedelta(days=8))
        assert result(one, None, NOW + timedelta(days=8)).kind == "not_yet"

    def test_other_changes_do_not(self):
        """Or saving another value would hide that it did not run."""
        one = a_schedule(When("days", 7, 30, (0, 1, 2, 3, 4)))
        save(one, NOW - timedelta(days=9))
        one.values, one.when = {"region": "South"}, WEEKDAYS
        save(one, NOW)
        assert result(one, None, NOW).kind == "did_not_run"

    def test_times_set_in_task_scheduler_are_nobody_s_to_miss(self):
        one = made_long_ago(DAILY)
        assert result(one, None, NOW, other_times=True) == (
            "not_yet", "grey", "Not run yet.")
        assert result(one, a_run(), NOW, other_times=True).kind == "worked"

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason=(
        "Windows has no way to give one process another time zone"))
    def test_the_clocks_change(self, monkeypatch):
        """They go from 02:00 to 03:00. Five minutes after 01:55 is 03:00."""
        monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
        time.tzset()
        try:
            one = made_long_ago(When("daily", 1, 55))
            one.made = "2027-03-01T00:00:00"
            before = a_run(started=datetime(2027, 3, 27, 1, 55, 2))
            for now, kind in ((datetime(2027, 3, 28, 3, 5), "worked"),
                              (datetime(2027, 3, 28, 3, 16), "did_not_run")):
                assert result(one, before, now).kind == kind
        finally:
            monkeypatch.undo()
            time.tzset()


def test_the_record_has_what_the_rule_asks_for(tmp_path):
    """The real record, and not only the stand-ins above."""
    runlog = pytest.importorskip("flograph.engine.runlog")
    flow = tmp_path / "Sales.flograph"
    one = a_schedule(DAILY, flow)
    save(one, NOW)
    writer = runlog.Writer(runlog.new_path(flow))
    writer.start(flow, "0.2", "schedule", one.id, {}, 240, datetime.now())
    now = datetime.now()
    assert result(one, runlog.last(flow, one.id), now).kind == "running"
    writer.wrote("n1", "Save", str(tmp_path / "a.pdf"))
    writer.lost("n2", "Total", "3 rows without a number")
    writer.finish(0, "4 of 4 steps ran.")
    writer.close()
    assert result(one, runlog.last(flow, one.id), now) == (
        "lost", "amber", "Worked, 1 file. A step left something out.")
    writer = runlog.Writer(tmp_path / "x" / "00001-20270101-073000-1.jsonl")
    writer.start(flow, "0.2", "schedule", one.id, {}, 240)
    writer.finish(0, "Done.", not_made=[("n1", "Save")])
    writer.close()
    assert result(one, runlog.read(writer.path), now).words == "Not made: Save."


class TestCountsOn:
    """Which steps a run is to miss: `counts_on`."""

    one = a_schedule(promised=["n1", "n2"], promised_at="2026-12-20T10:00:00")

    def run(self, day, wrote=(), not_made=(), id=""):
        return a_run(started=datetime(2026, 12, day, 7, 30),
                     schedule=id or self.one.id,
                     wrote=[entry(node_id) for node_id in wrote],
                     not_made=[(node_id, node_id) for node_id in not_made])

    def test_what_was_there_when_it_was_saved(self):
        assert counts_on(self.one, [], {"n1", "n2", "n3"}) == {"n1", "n2"}
        assert counts_on(a_schedule(), [], {"n1"}) == set()

    def test_a_step_that_was_added_later(self):
        runs = [self.run(24, ["n1"]), self.run(23, ["n1", "n3"])]
        assert counts_on(self.one, runs, {"n1", "n2", "n3"}) == {
            "n1", "n2", "n3"}

    def test_a_run_of_another_schedule_or_by_hand_says_nothing(self):
        runs = [self.run(24, ["n3"], id="00000000"),
                a_run(schedule="", wrote=[entry("n4")])]
        assert counts_on(self.one, runs, {"n1", "n2", "n3", "n4"}) == {
            "n1", "n2"}

    def test_saving_it_again_is_the_way_not_to_count_on_a_step(self):
        """The runs before that still say that it made a file."""
        assert counts_on(self.one, [self.run(19, ["n3"])],
                         {"n1", "n2", "n3"}) == {"n1", "n2"}

    def test_a_step_that_was_deleted_is_missed_once(self):
        runs = [self.run(23, ["n1", "n3"])]
        runs[0].steps = [entry("n2")]       # it sends a mail, say
        assert counts_on(self.one, runs, {"n1"}) == {"n1", "n2", "n3"}
        runs.insert(0, self.run(24, ["n1"], not_made=["n2", "n3"]))
        assert counts_on(self.one, runs, {"n1"}) == {"n1"}
        # one that is only switched off is missed at each run
        assert counts_on(self.one, runs, {"n1", "n2", "n3"}) == {
            "n1", "n2", "n3"}

    def test_a_step_that_no_run_knows_any_more_is_not_missed(self):
        """The one that told of it has been tidied away since, and what it was
        called with it."""
        assert counts_on(self.one, [self.run(24, ["n1"])], {"n1"}) == {"n1"}


# ----------------------------------------------------------------- the Windows task

LAUNCH = Launch(argv=[r"C:\envs\my env\Scripts\pythonw.exe", "-P", "-m",
                      "flograph", "run", "--schedule",
                      r"C:\Users\Ann & Bo\flograph\schedules\3f2a91bc.json"],
                workdir=r"C:\envs\my env\Scripts", kind="module", note="")
EVERY_KIND = [DAILY, WEEKDAYS, When("days", 18, 5, (0, 3)),
              When("monthly", 6, 0, day=1), When("monthly", 6, 0, day=0)]


@pytest.mark.parametrize("when", EVERY_KIND)
def test_the_task_says_what_the_schedule_does(when):
    one = a_schedule(when, r"C:\Données\Sales (R&D) 'x'.flograph", wake=True)
    xml = task_xml(one, LAUNCH, r"PC\ann", NOW)
    task = read_task(xml)
    assert schedules.same_times(task.when, when)
    assert task.program == (LAUNCH.argv[0], subprocess.list2cmdline(
        LAUNCH.argv[1:]), LAUNCH.workdir)
    assert task.logon == "InteractiveToken" and task.enabled
    # a laptop on battery, a PC that was off, a run that has got stuck
    assert {name: task.settings[name] for name in (
        "DisallowStartIfOnBatteries", "StopIfGoingOnBatteries",
        "StartWhenAvailable", "WakeToRun", "MultipleInstancesPolicy",
        "ExecutionTimeLimit")} == {
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false", "StartWhenAvailable": "true",
        "WakeToRun": "true", "MultipleInstancesPolicy": "IgnoreNew",
        "ExecutionTimeLimit": "255"}
    assert difference(one, LAUNCH, xml) is None
    # no time that has passed: Windows might take it for one it missed
    assert f"<StartBoundary>{next_due(when, NOW).isoformat()}</" in xml


def test_no_value_is_on_the_command_line():
    one = a_schedule(values={"region": "Nørrebro"})
    assert "Nørrebro" not in task_xml(one, LAUNCH, r"PC\ann", NOW)


def test_the_name_of_the_task():
    one = a_schedule(flow="Sales report.flograph")
    assert task_name(one) == rf"\flograph\Sales report {one.id}"
    long = a_schedule(flow="x" * 200 + ".flograph")
    assert task_name(long) == rf"\flograph\{'x' * 100} {long.id}"


@pytest.mark.parametrize("change, words", [
    ({"argv": ["C:\\" + "x" * 300 + ".exe"]}, "longer than 260"),
    ({"workdir": "C:\\" + "x" * 300}, "longer than 260"),
    ({"argv": ["p.exe", r"C:\a%PATH%b\x.json"]}, "%PATH%"),
    ({"argv": ["p.exe", r"C:\$(Arg0)\x.json"]}, r"\$\(")])
def test_what_windows_would_not_start(change, words):
    launch = Launch(**{**vars(LAUNCH), **change})
    with pytest.raises(ValueError, match=words):
        task_xml(a_schedule(), launch, r"PC\ann", NOW)


def test_one_percent_sign_is_no_variable():
    launch = Launch(**{**vars(LAUNCH), "argv": ["p.exe", r"C:\100% x\x.json"]})
    assert "100% x" in task_xml(a_schedule(), launch, r"PC\ann", NOW)


REPEATED = ("<Repetition><Interval>PT30M</Interval><Duration>PT10H</Duration>"
            "</Repetition><ScheduleByDay>")


@pytest.mark.parametrize("old, new", [
    ("T07:30:00</Start", "T08:30:00</Start"),
    ("T07:30:00</Start", "T07:30:15</Start"),
    ("T07:30:00</Start", "T07:30:00+02:00</Start"),
    ("<DaysInterval>1<", "<DaysInterval>3<"),
    ("<ScheduleByDay>", REPEATED),
    ("</StartBoundary>", "</StartBoundary><RandomDelay>PT5M</RandomDelay>"),
    ("</CalendarTrigger>", "</CalendarTrigger><LogonTrigger />"),
    ("<Enabled>true</Enabled>\n      <Start",
     "<Enabled>false</Enabled>\n      <Start"),
])
def test_other_times_than_flograph_s_are_told_apart(old, new):
    one = a_schedule(DAILY)
    xml = task_xml(one, LAUNCH, r"PC\ann", NOW)
    assert xml.count(old) == 1
    found = difference(one, LAUNCH, xml.replace(old, new))
    assert found.kind == "times" and "Windows Task Scheduler" in found.words


def test_the_times_that_count_are_named():
    one = a_schedule(DAILY)
    xml = task_xml(one, LAUNCH, r"PC\ann", NOW)
    assert difference(one, LAUNCH, xml.replace("T07:30:00</S", "T23:59:00</S")
                      ).words == (
        "Its times were changed in Windows Task Scheduler, to every day at "
        "23:59. They count until you save the schedule again.")
    # ones that flograph has no words for
    assert difference(one, LAUNCH, xml.replace("T07:30:00</S", "T07:30:15</S")
                      ).words == (
        "Its times were changed in Windows Task Scheduler. They count until "
        "you save the schedule again.")


@pytest.mark.parametrize("script", [
    "flograph 0.1.32.py", "flograph_0.1.32.py", "a -m b/main.py", "",
    "my\u3000apps/main.py", "my\u00a0apps/main.py"])
def test_what_the_task_starts_has_gone(tmp_path, script):
    python = tmp_path / "my env" / "pythonw.exe"
    script = script and tmp_path / script
    files = list(filter(None, (python, script)))
    for file in files:
        file.parent.mkdir(exist_ok=True)
        file.write_text("")
    launch = Launch([str(python), "-P", *([str(script)] if script else [
        "-m", "flograph"]), "run", "--schedule", "x.py"], str(tmp_path), "", "")
    task = read_task(task_xml(a_schedule(), launch, r"PC\ann", NOW))
    assert schedules.starts(task) == str(files[-1])
    assert schedules.gone(task) == ""
    for file in reversed(files):
        file.unlink()
        assert schedules.gone(task) == str(file)


@pytest.mark.parametrize("name", ["user", "my user", "my\u3000user",
                                  "my\u00a0user"])
def test_where_the_task_looks_for_its_schedule(tmp_path, name):
    file = tmp_path / name / "1a2b3c4d.json"
    file.parent.mkdir()
    file.write_text("")
    launch = Launch(["pythonw", "-P", "-m", "flograph", "run", "--schedule",
                     str(file)], "", "", "")
    task = read_task(task_xml(a_schedule(), launch, r"PC\ann", NOW))
    assert schedules.moved(task) == ""
    file.unlink()
    assert schedules.moved(task) == str(file)
    # it starts something else, which somebody has put there
    assert schedules.moved(task._replace(program=("a.exe", "run", ""))) == ""


def test_a_program_without_its_folder_is_not_looked_for():
    """Windows finds it by PATH. flograph doesn't write one like that."""
    launch = Launch(["pythonw", "-m", "flograph"], "", "", "")
    assert schedules.gone(read_task(task_xml(a_schedule(), launch, r"PC\ann",
                                             NOW))) == ""


def test_a_task_with_no_times_at_all():
    xml = task_xml(a_schedule(DAILY), LAUNCH, r"PC\ann", NOW)
    start, end = xml.index("<CalendarTrigger>"), xml.index("</Triggers>")
    assert read_task(xml[:start] + xml[end:]).when is None


def test_a_task_that_cannot_be_read():
    for odd in ("", "<Task", "not XML at all"):
        with pytest.raises(ValueError):
            read_task(odd)
    # and one that somebody has taken a part out of has no times
    xml = task_xml(a_schedule(DAILY), LAUNCH, r"PC\ann", NOW)
    part = "<DaysInterval>1</DaysInterval>"
    assert part in xml and read_task(xml.replace(part, "")).when is None


def test_the_other_differences():
    one = a_schedule()
    xml = task_xml(one, LAUNCH, r"PC\ann", NOW)
    another = Launch(**{**vars(LAUNCH), "argv": ["D:\\new\\pythonw.exe",
                                                 *LAUNCH.argv[1:]]})
    found = difference(one, another, xml)
    assert found.kind == "program" and LAUNCH.argv[0] in found.words
    one.paused = True
    assert difference(one, LAUNCH, xml).kind == "switched"
    paused = task_xml(one, LAUNCH, r"PC\ann", NOW)
    assert difference(one, LAUNCH, paused) is None
    one.paused = False
    assert "switched off in Windows" in difference(one, LAUNCH, paused).words


def test_what_windows_did_not_keep():
    """It leaves out what goes without saying, and writes lengths its way."""
    xml = task_xml(a_schedule(), LAUNCH, r"PC\ann", NOW)
    same = (xml.replace("<AllowHardTerminate>true</AllowHardTerminate>", "")
            .replace("<Hidden>false</Hidden>", "").replace("PT255M", "PT4H15M")
            .replace(r"PC\ann", "S-1-5-21-1-2-3-1001"))
    assert not_kept(xml, same) == []
    for old, new, name in (
            # its own answers, when it drops a setting, are not flograph's
            ("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", "",
             "StopIfGoingOnBatteries"),
            ("<Priority>6</Priority>", "", "Priority"),
            ("PT255M", "PT72H", "ExecutionTimeLimit"),
            ("T07:30", "T08:30", "Triggers"), ("pythonw", "python", "Actions"),
            ("<LogonType>InteractiveToken</LogonType>", "", "LogonType")):
        assert not_kept(xml, xml.replace(old, new)) == [name]


# --------------------------------------------------------------------- cron

UNIX = Launch(argv=["/data/my env/bin/python", "-P", "-m", "flograph", "run",
                    "--schedule", "/home/ann/100%/schedules/3f2a91bc.json"],
              workdir="/data/my env/bin", kind="module", note="")


@pytest.mark.parametrize("when, times", [
    (DAILY, "30 7 * * *"), (WEEKDAYS, "30 7 * * 1-5"),
    (When("days", 18, 5, (0, 3)), "5 18 * * 1,4"),
    (When("days", 18, 5, (6, 5)), "5 18 * * 0,6"),       # Sunday is 0
    (When("days", 18, 5, tuple(range(7))), "5 18 * * *"),
    (When("monthly", 6, 0, day=15), "0 6 15 * *")])
def test_the_line_for_cron(when, times):
    line = cron_line(a_schedule(when), UNIX)
    assert line.startswith(times + " ")
    command = line[len(times) + 1:]
    assert r"100\%" in command      # to cron a bare one is the end of the line
    assert shlex.split(command.replace(r"\%", "%")) == UNIX.argv


def test_what_cron_cannot_say():
    with pytest.raises(ValueError, match="last day of a month"):
        cron_line(a_schedule(When("monthly", 6, 0, day=0)), UNIX)
    with pytest.raises(ValueError, match="at least one day"):
        cron_line(a_schedule(When("days", 6, 0)), UNIX)


# ----------------------------------------------------------------- the results

def test_windows_result_in_words():
    assert windows_result_in_words(0) == "It worked."
    assert "running" in windows_result_in_words(0x41301)
    assert "not run yet" in windows_result_in_words(0x41303)
    # as a number with a sign, which is how it can arrive
    assert windows_result_in_words(-2147024894) == windows_result_in_words(
        0x80070002) == "It could not start: the program is no longer there."
    assert "0x0000002A" in windows_result_in_words(42)
    # Python ends with these two as well, when flograph is not there or is
    # half of an update
    assert windows_result_in_words(1) == (
        "flograph itself could not start, or something failed.")
    assert windows_result_in_words(2) == (
        "flograph did not start the flow, or its own files are no longer "
        "there.")


def test_the_schedules_need_no_qt():
    """The process that looks after a scheduled run reads them, and is to stay
    small."""
    code = ("import sys, flograph.schedules, flograph.launch;"
            "print([m for m in sys.modules if m.split('.')[0] in"
            " ('PySide6', 'shiboken6', 'pandas', 'numpy')])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True)
    assert done.stdout.strip() == "[]", done.stderr
