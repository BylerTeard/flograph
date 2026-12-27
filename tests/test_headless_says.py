"""What `flograph run` says, and writes down, when nobody is there to ask it
again: every line arrives, no key is in one, and a value that was asked for and
not used stops the run. The runs are processes of their own.
"""
import json
import os
import re
import sys

import pytest

from flograph.core import NodeRegistry
from flograph.engine import ExecutionEngine, cache_persistence, runlog
from tests.headless_runs import BOOM, STEP, Flow, ran

# made up
KEY = "ghp_" + "a1B2c3D4e5F6" * 3
PASSWORD = "x7Kp-92mQ-vv31L"


@pytest.fixture(scope="module")
def registry():
    reg = NodeRegistry()
    reg.load_builtins()
    return reg


@pytest.fixture
def flow(registry, tmp_path):
    (tmp_path / "work").mkdir()
    return Flow(registry, tmp_path / "work")


def says(text, then=""):
    """A step's script that says this on every stream it has."""
    return f"""
NODE = {{"label": "Says", "category": "Test", "version": "1.0",
        "inputs": [("value", "any", {{"optional": True}})],
        "outputs": [("out", "any")]}}
def run(ctx, value=None):
    import sys
    text = {ascii(text)}
    print("printed " + text)
    print("on stderr " + text, file=sys.stderr)
    ctx.log("logged " + text)
    ctx.lost("lost " + text)
    {then or "pass"}
    return {{"out": 1}}
"""


# --------------------------------------------------------------- printing it

def test_no_key_is_printed(flow):
    flow.graph.set_env_path(".env")
    (flow.folder / ".env").write_text(
        f"API_KEY={KEY}\nDB_PASSWORD={PASSWORD}\n")
    flow.step("Says", script=says(f"{KEY} and {PASSWORD}"))
    flow.step("Fails", script=says("x", f"raise RuntimeError('no: {KEY}')"))
    result = flow.run()
    assert result.returncode == 1
    assert "[Fails] FAILED: no: " in result.stderr
    recorded = flow.run("--record", str(flow.record))
    log = flow.record.with_suffix(".log").read_text(encoding="utf-8")
    assert "printed " in result.stdout and "printed " in log    # it said it
    for text in (result.stdout, result.stderr, log, recorded.stdout,
                 recorded.stderr, flow.record.read_text(encoding="utf-8")):
        assert KEY not in text
        assert PASSWORD not in text


@pytest.mark.parametrize("name, value", [
    ("token", KEY), ("db_password", "Copper-Kettle-73q")])
def test_a_key_given_on_the_command_line_is_not_printed(flow, name, value):
    """The second is one by its name alone."""
    flow.variables(f"{name} = none")
    flow.step("Says", text=f"uses ${{{name}}}")
    for args in ((), ("--record", str(flow.record))):
        result = flow.run(f"--var={name}={value}", *args)
        assert result.returncode == 0, result.stderr
        assert value not in result.stdout + result.stderr
        assert args or "[Says] has uses <hidden" in result.stdout
    log = flow.record.with_suffix(".log").read_text(encoding="utf-8")
    assert "[Says] has uses <hidden" in log and value not in log


ODD = "2 → 3 ✅ Žluť"


def test_a_character_the_console_does_not_have_costs_no_line(flow):
    """A step that logged an arrow ended there: on a PC with Western European
    settings, the line and all behind it were gone."""
    flow.step("Says", script=says(ODD))
    result = flow.run(env={"PYTHONIOENCODING": "cp1252"}, encoding="cp1252")
    assert result.returncode == 0, result.stderr
    assert "[Says] logged 2 ? 3 ?" in result.stdout
    assert "[Says] on stderr 2 \\u2192 3" in result.stderr
    assert result.stderr.strip().splitlines()[-1].startswith("1/1 nodes")


def test_run_flow_reads_every_letter(flow):
    """It reads its child as UTF-8, and the child wrote what this PC does."""
    answer = flow.step("Says", script=says(ODD))
    out = flow.add("flograph.scripting.flow_output", "Answer", answer,
                   name="answer")
    assert out
    result = flow.run("--capture-output", "answer", "--capture-file",
                      str(flow.folder / "answer.bin"),
                      env={"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"})
    assert result.returncode == 0, result.stderr
    assert f"[Says] logged {ODD}" in result.stdout
    assert f"[Says] on stderr {ODD}" in result.stderr


def test_each_line_is_out_before_the_next_step(flow):
    """What was said before a crash is what tells of it."""
    first = flow.step("First", text="1")
    flow.step("Crash", first, script=says("the last words", "ctx.log('x');"
                                          " import os; os._exit(3)"))
    result = flow.run()
    assert result.returncode == 3
    assert "[First] has 1" in result.stdout


def test_nobody_listening_costs_nothing(flow):
    """As a task of Windows has it: under pythonw there are no streams."""
    flow.text_file()
    result = flow.in_python(
        "import sys\n"
        "keep, sys.stdout, sys.stderr = sys.stderr, None, None\n"
        "from flograph.engine.headless import main\n"
        "code = main(sys.argv[1:])\n"
        "sys.stderr = keep\n"
        "sys.exit(code)\n")
    assert result.returncode == 0, result.stderr
    assert (flow.folder / "letter.txt").read_text() == "hello"


def test_a_step_of_ones_own_says_at_which_line_it_stopped(flow):
    flow.step("Mine", script=BOOM)
    result = flow.run()
    line = 1 + BOOM.splitlines().index(
        '    raise RuntimeError("deliberate failure")')
    assert "[Mine] FAILED: deliberate failure" in result.stderr
    # with nothing of what stands in quotes: that can be a password
    assert (f"[Mine] That was at line {line} of its code: raise "
            f'RuntimeError("…")') in result.stderr


def test_a_built_in_step_says_nothing_of_its_code(flow):
    flow.add("flograph.io.read_csv", "Prices", path="not_there.csv")
    result = flow.run()
    assert "[Prices] FAILED: " in result.stderr
    assert "of its code" not in result.stderr


# ------------------------------------------------------- where it was started

def test_a_path_without_a_folder_is_from_where_it_was_typed(flow):
    """As every other command has it. There is a file of that name beside the
    project as well, and with that one nobody would notice."""
    here = flow.folder.parent
    (here / "in.txt").write_text("42")
    (flow.folder / "in.txt").write_text("the old one")
    flow.variables("file = none")
    flow.step("Reads", text="${file}", script=STEP.replace(
        "has {", "has {open(ctx.params['text']).read()} from {"))
    flow.text_file(path="out/letter.txt")
    (here / "out").mkdir()
    flow.save()
    result = flow.run("--var", "file=in.txt", cwd=here, python=(
        "-m", "flograph", "run", "work/flow.flograph"))
    assert result.returncode == 0, result.stderr
    assert "[Reads] has 42" in result.stdout
    assert (here / "out" / "letter.txt").read_text() == "hello"


def test_paths_on_the_command_line_are_from_where_it_was_typed(flow):
    flow.env["FLOGRAPH_USER_DIR"] = "own"
    answer = flow.step("Answer", text="42")
    flow.add("flograph.scripting.flow_output", "Out", answer, name="answer")
    flow.save()
    here = flow.folder.parent
    result = flow.run(python=("-m", "flograph", "run", "work/flow.flograph",
                              "--capture-output", "answer", "--capture-file",
                              "answer.bin", "--record", "runs/one.jsonl"),
                      cwd=here)
    assert result.returncode == 0, result.stderr
    assert (here / "answer.bin").is_file()
    assert (here / "runs" / "one.jsonl").is_file()
    assert not (flow.folder / "own").exists()


# --------------------------------------------------------- --var that is not used

NOT_RUN = "Nothing below it was run."


def test_what_is_wired_into_variables_comes_first(flow):
    """The run went on with the other value, and the report said nothing."""
    above = flow.step("From above", script=STEP.replace(
        'ctx.params["text"] or value}', '{"region": "West"}}').replace(
        "ctx.params['text'] or value", "1"))
    settings = flow.variables("region = East")
    flow.graph.connect(above.id, "out", settings.id, "values")
    flow.step("Below", text="${region}")
    flow.text_file(text="${region}")
    assert ran(flow.run()) == ["From above", "Below"]
    result = flow.run("--var", "region=North")
    assert result.returncode == 1
    assert ("The variable region was to be North, but [Settings] gives West: "
            "what [From above] hands to it comes first.") in result.stderr
    assert NOT_RUN in result.stderr
    assert ran(result) == ["From above"]
    assert "not reached" in result.stderr.strip().splitlines()[-1]


def test_a_value_that_is_wired_in_and_the_same_is_fine(flow):
    above = flow.step("From above", script=STEP.replace(
        'ctx.params["text"] or value}', '{"rate": 1.50}}'))
    settings = flow.variables("rate = 2")
    flow.graph.connect(above.id, "out", settings.id, "values")
    flow.step("Below", text="${rate}")
    result = flow.run("--var", "rate=1.5")
    assert result.returncode == 0, result.stderr
    assert "Below" in ran(result)


SLIDER = {"variable": "top", "value": 5, "minimum": 0, "maximum": 10}


@pytest.mark.parametrize("asked, given", [("7", "7"), ("7.0", "7"),
                                          ("50", None), ("7.4", None)])
def test_a_slider_goes_no_further_than_its_limits(flow, asked, given):
    flow.add("flograph.input.slider", "Top", **SLIDER)
    flow.step("Below", text="the first ${top}")
    result = flow.run("--var", f"top={asked}")
    if given:
        assert result.returncode == 0, result.stderr
        assert f"[Below] has the first {given}" in result.stdout
        return
    assert result.returncode == 1 and not ran(result)
    assert (f"The variable top was to be {asked}, but [Top] gives "
            f"{'10' if asked == '50' else '7'}: its limits and decimals go no "
            f"further.") in result.stderr


def test_a_date_goes_no_further_than_its_limits(flow):
    flow.add("flograph.input.date", "Day", variable="day", value="2026-01-10",
             minimum="2026-01-01", maximum="2026-01-31")
    flow.step("Below", text="on ${day}")
    assert flow.run("--var", "day=2026-01-20").returncode == 0
    result = flow.run("--var", "day=2026-02-20")
    assert result.returncode == 1 and not ran(result)
    assert ("The variable day was to be 2026-02-20, but [Day] gives "
            "2026-01-31") in result.stderr


@pytest.mark.parametrize("wired", [False, True])
def test_a_choice_needs_the_option(flow, wired):
    """The card shows another one then, and the flow went on with a region
    that nobody has: a report with no rows."""
    options = "West\nSouth" if wired else "North\nWest\nSouth"
    choice = flow.add("flograph.input.choice", "Region", variable="region",
                      value="West", items="North\nWest" if wired else options)
    if wired:
        above = flow.step("Regions", script=STEP.replace(
            'ctx.params["text"] or value}', '["West", "South"]}'))
        flow.graph.connect(above.id, "out", choice.id, "options")
    flow.step("Below", text="in ${region}")
    result = flow.run("--var", "region=South")
    assert result.returncode == 0, result.stderr
    assert "[Below] has in South" in result.stdout
    result = flow.run("--var", "region=Nowhere")
    assert result.returncode == 1 and "Below" not in ran(result)
    assert ("The variable region was to be Nowhere, but [Region] has no option "
            "Nowhere. It has " + ("South, West" if wired else
                                  "North, West, South")) in result.stderr


def test_all_is_what_the_choice_offers_first(flow):
    """It stands in the list on the card, and is a blank when picked there."""
    choice = flow.add("flograph.input.choice", "Region", variable="region",
                      value="West", items="North\nWest", all_option=True)
    flow.step("Below", text="in '${region}'")
    result = flow.run("--var", "region=(All)")
    assert result.returncode == 0, result.stderr
    assert "[Below] has in ''" in result.stdout
    # where it isn't offered, it is no option
    flow.graph.set_param(choice.id, "all_option", False)
    result = flow.run("--var", "region=(All)")
    assert result.returncode == 1 and "no option (All)" in result.stderr


def test_a_control_with_code_of_its_own_is_not_judged(flow):
    slider = flow.add("flograph.input.slider", "Top", **SLIDER)
    flow.graph.set_code(slider.id, slider.source.replace(
        "def run(ctx", "def _was(ctx") + "\ndef run(ctx, **inputs):\n"
        "    return {'value': 1000}\n")
    flow.step("Below", text="${top}")
    result = flow.run("--var", "top=7")
    assert result.returncode == 0, result.stderr
    assert "[Below] has 1000" in result.stdout


@pytest.mark.parametrize("kind, value", [
    ("colour", "mauve-ish"), ("time", "half past"), ("variables", "a\nb")])
def test_a_value_that_can_not_be_one_starts_nothing(flow, kind, value):
    if kind == "variables":
        flow.variables("it = 1")
    else:
        flow.add(f"flograph.input.{kind}", "It", variable="it")
    flow.step("Below", text="${it}")
    result = flow.run("--var", f"it={value}")
    assert result.returncode == 2
    assert "the variable it can't be set" in result.stderr and not ran(result)


# ------------------------------------------------------------ writing it down

def saved_with(flow, qtbot, change=lambda graph: None):
    """The project with its results in it, as the window saves one."""
    flow.save()
    engine = ExecutionEngine(flow.graph)
    folder = os.getcwd()
    os.chdir(flow.folder)
    try:
        with qtbot.waitSignal(engine.run_finished, timeout=30000):
            engine.run_all()
    finally:
        os.chdir(folder)
    change(flow.graph)
    cache_persistence.write_project(
        flow.path, cache_persistence.plan_project_save(
            flow.graph, engine.cache, engine.history))


def test_a_saved_result_that_belongs_to_another_value(flow, qtbot):
    """North's figures, in a run for South. That it stays as it is, is what
    freezing is for, and somebody has to hear of it all the same."""
    flow.variables("region = North")
    kept = flow.step("Kept", text="${region}")
    flow.step("Below", kept)
    saved_with(flow, qtbot, lambda graph: graph.set_frozen(
        kept.id, True, cache_persistence.freeze_fingerprint(graph, kept.id)))
    for number, (region, outcome) in enumerate(
            [("North", runlog.WORKED), ("South", runlog.AMBER)]):
        record = flow.record.with_name(f"{number}.jsonl")
        result = flow.run("--var", f"region={region}", "--record", str(record),
                          save=False)
        assert result.returncode == 0, result.stderr
        run = runlog.read(record)
        assert run.outcome == outcome
        assert [e.behind for e in run.saved] == [region == "South"]
        assert ("[Kept] its saved result is used although its settings, or "
                "something above it, have changed since, from " in
                run.log.read_text(encoding="utf-8")) == (region == "South")


@pytest.mark.parametrize("always", [False, True])
def test_and_one_in_a_flow_that_it_runs(flow, registry, qtbot, always):
    """Run Flow hands on North's figures for South. A file that has changed
    since is what a step is frozen against, and there nothing is said."""
    (flow.folder / "child").mkdir()
    child = Flow(registry, flow.folder / "child")
    prices = child.folder / "prices.csv"
    prices.write_text("a\n1\n")
    child.variables("region = North")
    kept = [child.step("Kept", text="${region}"),
            child.add("flograph.io.read_csv", "Prices", path=str(prices))]
    # what it gave went into the one below, which is frozen as it was then
    kept.append(child.step("Below", kept[0]))
    for name, step in zip(("region", "prices", "below"), kept):
        child.add("flograph.scripting.flow_output", name, step, name=name)
    saved_with(child, qtbot, lambda graph: [graph.set_frozen(
        node.id, True, cache_persistence.freeze_fingerprint(graph, node.id))
        for node in kept])
    os.utime(prices, (os.path.getmtime(prices) + 100,) * 2)
    calls = flow.add("flograph.scripting.run_flow", "Child",
                     project=str(child.path), always_run=always)
    for region, output, says in [
            ("North", "region", ""), ("South", "region", "Kept"),
            ("South", "prices", ""), ("South", "below", "Kept")]:
        flow.graph.set_param(calls.id, "output", output)
        flow.graph.set_param(calls.id, "variables", f"region = {region}")
        record = flow.record.with_name(f"{region}-{output}.jsonl")
        result = flow.run("--record", str(record))
        assert result.returncode == 0, result.stderr
        run = runlog.read(record)
        assert run.outcome == (runlog.AMBER if says else runlog.WORKED)
        assert [e.says for e in run.lost] == ([
            f"In flow.flograph, {says}: it is frozen, and its saved result "
            f"belongs to other settings than this run has. Unfreeze it there "
            f"to have it run"] if says else [])


def test_the_record_has_what_happened(flow, qtbot):
    prices = flow.folder / "prices.csv"
    prices.write_text("a\n1\n")
    used = flow.add("flograph.io.read_csv", "Prices", path=str(prices))
    kept = flow.step("Kept", used)
    below = flow.step("Below", kept)
    lost = flow.step("Loses", script=says("3 rows"))
    letter = flow.text_file()
    off = flow.step("Off", lost)
    flow.step("Under it", off)
    saved_with(flow, qtbot, lambda graph: (
        graph.set_frozen(kept.id, True), graph.set_active(off.id, False)))
    os.utime(prices, (os.path.getmtime(prices) + 100,) * 2)
    result = flow.run("--record", str(flow.record), save=False)
    assert result.returncode == 0, result.stderr
    run = runlog.read(flow.record)

    assert run.code == 0 and run.outcome == runlog.AMBER
    assert run.sentence.startswith("It worked: 5 steps ran, 1 used a saved "
                                   "result, 2 left out.")
    assert {s.label for s in run.steps if s.outcome == "ran"} == {
        "Prices", "Below", "Loses", "Letter text", "Letter"}
    assert [(e.label, e.changed) for e in run.saved] == [("Kept", True)]
    assert run.saved[0].when is not None
    assert [(e.node_id, e.path) for e in run.wrote] == [
        (letter.id, str(flow.folder / "letter.txt"))]
    assert [e.path for e in run.read] == [str(prices)]
    assert [e.label for e in run.lost] == ["Loses"]
    assert [e.label for e in run.left_out] == ["Off"]
    assert "and the 1 node below it are left out" in run.left_out[0].says
    assert (f"[Kept] is frozen, so its saved result is used. It is from "
            f"{runlog.moment_in_words(run.saved[0].when)}, and a file it came "
            f"from has changed since") in result.stderr
    log = flow.record.with_suffix(".log").read_text(encoding="utf-8")
    assert "[Loses] logged 3 rows" in log and below.label in log


def test_what_a_step_says_is_in_the_log_and_not_printed_as_well(flow):
    """What a run with a record prints goes into a file without a limit, for
    the day it crashes. A step that prints for hours filled the disk with it.
    """
    flow.step("Says", script=says("x", "raise RuntimeError('no')"))
    result = flow.run("--record", str(flow.record))
    log = flow.record.with_suffix(".log").read_text(encoding="utf-8")
    for words in ("printed x", "on stderr x", "logged x"):
        assert f"[Says] {words}" in log
        assert words not in result.stdout + result.stderr
    assert "[Says] FAILED: no" in result.stderr


def test_without_a_place_for_the_record_it_is_printed(flow):
    flow.record.parent.write_text("a file where the folder should be")
    flow.step("Says", script=says("x"))
    result = flow.run("--record", str(flow.record))
    assert result.returncode == 0, result.stderr
    assert "[Says] printed x" in result.stdout


def test_the_record_of_a_failure(flow):
    top = flow.step("Top", script=BOOM)
    flow.step("Under it", top)
    result = flow.run("--record", str(flow.record))
    assert result.returncode == 1
    run = runlog.read(flow.record)
    assert (run.code, run.outcome, run.not_reached) == (1, runlog.FAILED, 1)
    assert run.sentence == "[Top] failed, and 1 step after that did not run."
    assert [(e.node_id, e.says) for e in run.failed] == [
        (top.id, "deliberate failure")]
    assert "Traceback" in flow.record.with_suffix(".log").read_text(
        encoding="utf-8")


def test_a_run_that_did_not_start_says_why_in_the_record(flow):
    flow.step("Top")
    result = flow.run("--record", str(flow.record), "--var", "nope=1")
    assert result.returncode == 2
    run = runlog.read(flow.record)
    assert run.code == 2 and run.outcome == runlog.FAILED
    assert run.sentence == "no variable named nope in this project"


def test_an_ordinary_run_keeps_none(flow):
    flow.step("Top")
    assert flow.run().returncode == 0
    assert not flow.record.parent.exists()
    assert not (flow.folder / "user" / "runs").exists()


# -------------------------------------------------- with nobody there to see it

def test_a_run_that_made_nothing_did_not_work(flow):
    """Its only report is switched off: exit code 0 would be a quiet morning
    with no report in it."""
    letter = flow.text_file()
    flow.graph.set_active(letter.id, False)
    assert flow.run().returncode == 0       # somebody is there, and reads it
    result = flow.run("--record", str(flow.record))
    assert result.returncode == 1
    run = runlog.read(flow.record)
    assert run.outcome == runlog.NOTHING
    assert run.not_made == [(letter.id, "Letter")]
    assert run.sentence == "Nothing was made: [Letter] is switched off."
    assert run.sentence in result.stderr


def test_with_a_step_of_ones_own_nobody_can_tell(flow):
    """It may have made something. That the rest was left out is said."""
    flow.step("Mine")
    letter = flow.text_file()
    flow.graph.set_active(letter.id, False)
    assert flow.run("--record", str(flow.record)).returncode == 0
    run = runlog.read(flow.record)
    assert run.outcome == runlog.AMBER
    assert run.not_made == [(letter.id, "Letter")]


def test_a_run_that_made_only_a_part_says_so(flow):
    flow.text_file("Letter")
    other = flow.text_file("Other", path="other.txt")
    flow.graph.set_active(other.id, False)
    result = flow.run("--record", str(flow.record))
    assert result.returncode == 0, result.stderr
    run = runlog.read(flow.record)
    assert run.outcome == runlog.AMBER and run.not_made == [(other.id, "Other")]


def test_a_flow_that_makes_nothing_by_itself_is_no_failure(flow):
    """It may be there for what a step of the user's own does."""
    flow.step("Mine")
    assert flow.run("--record", str(flow.record)).returncode == 0
    assert runlog.read(flow.record).outcome == runlog.WORKED


def test_what_a_schedule_was_never_promised_is_not_missed(flow):
    """Left out when the schedule was made, and known to its maker: only the
    outside half knows what was promised."""
    flow.text_file("Letter")
    other = flow.text_file("Other", path="other.txt")
    flow.graph.set_active(other.id, False)
    flow.save()
    writer = runlog.Writer(flow.record)
    writer.start(str(flow.path), "0", by="schedule", schedule="daily",
                 values={}, limit_minutes=0, due=None)
    writer.close()
    assert flow.run("--record", str(flow.record)).returncode == 0
    assert runlog.read(flow.record).outcome == runlog.WORKED


def test_a_saved_value_for_another_variable_is_not_handed_out(flow, qtbot):
    """Run Flow asks for North where the project was saved with a table wired
    in that says West: the saved answer is West's."""
    above = flow.step("From above", script=STEP.replace(
        'ctx.params["text"] or value}', '{"region": "West"}}'))
    settings = flow.variables("region = East")
    flow.graph.connect(above.id, "out", settings.id, "values")
    below = flow.step("Below", text="${region}")
    flow.add("flograph.scripting.flow_output", "Out", below, name="answer")
    saved_with(flow, qtbot)
    out = str(flow.folder / "answer.bin")
    capture = ("--capture-output", "answer", "--capture-file", out)
    result = flow.run(*capture, save=False)
    assert "using saved output" in result.stderr
    result = flow.run(*capture, "--var", "region=North", save=False)
    assert result.returncode == 1
    assert "The variable region was to be North" in result.stderr
