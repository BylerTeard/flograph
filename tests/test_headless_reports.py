"""`flograph run` saves reports, with no window anywhere: a flow that is run by
a schedule is there to make one.

What draws them needs much more of Qt than a run has otherwise, so a run that
draws nothing must not load it. The runs are processes of their own, as they
are for a user. On Linux they are given no display.
"""
import os
import re
import subprocess
import sys
from datetime import datetime

import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QFontDatabase

from flograph.core import (
    NodeRegistry, app_facts, clock, page_setup, serialization,
)
from flograph.engine import ExecutionEngine, runlog
from tests.headless_runs import BOOM, Flow

QPdfDocument = pytest.importorskip("PySide6.QtPdf").QPdfDocument

SALES = ([("region", "text"), ("revenue", "number")],
         [("North", 1234567.5), ("South", -98765.25), ("Élan", 45210)])


@pytest.fixture(scope="module")
def registry():
    reg = NodeRegistry()
    reg.load_builtins()
    return reg


@pytest.fixture
def flow(qapp, registry, tmp_path):
    if not QFontDatabase.families():
        pytest.skip("this machine has no fonts to write a report with")
    (tmp_path / "work").mkdir()
    flow = Flow(registry, tmp_path / "work")
    # What a schedule has, not what the suite has: Windows itself, with
    # nothing shown, and on Linux no display at all.
    for name in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
        flow.env.pop(name, None)
    return flow


def words(path):
    document = QPdfDocument()
    document.load(str(path))
    try:
        return "\n".join(document.getAllText(page).text()
                         for page in range(document.pageCount()))
    finally:
        document.close()


def colours(path):
    """How many the pages of this PDF have that are neither grey nor pale: a
    chart has some, and letters on paper have none."""
    document = QPdfDocument()
    document.load(str(path))
    try:
        seen = set()
        for page in range(document.pageCount()):
            image = document.render(page, QSize(300, 424))
            seen |= {image.pixelColor(x, y).name() for x in range(0, 300, 2)
                     for y in range(0, 424, 2) if image.pixelColor(
                         x, y).saturation() > 100}
        return len(seen)
    finally:
        document.close()


def sales_page(flow, more=""):
    table = flow.table(*SALES)
    flow.add("flograph.viz.show_table", "Sales Table", table,
             format_rules="revenue format ,.2f\nrevenue < 0 => bg red")
    flow.add("flograph.viz.show_plot", "Plot", table, kind="bar", x="region",
             y="revenue", title="Revenue by region")
    flow.add("flograph.viz.card", "Total", table, column="revenue",
             aggregation="Sum", format=",.2f")
    return flow.page("# Weekly sales\n\nThe total is ![[Total]].\n\n"
                     "![[Sales Table]]\n\n![[Plot]]\n\nIn ![[flograph.file]] "
                     "all was ![[flograph.status]].\n" + more)


def test_reports_are_saved(flow):
    page = sales_page(flow)
    flow.report(page, "HTML")
    flow.report(page, "PDF")
    flow.report(page, "Markdown")
    result = flow.run()
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip().splitlines()[-1] == "7/7 nodes completed"

    web = (flow.folder / "Weekly.html").read_text(encoding="utf-8")
    pdf = words(flow.folder / "Weekly.pdf")
    markdown = (flow.folder / "Weekly.md").read_text(encoding="utf-8")
    assert "![[Sales Table]]" in markdown       # it names what it shows
    for text in (web, pdf):
        assert "1,181,012.25" in text and "Weekly sales" in text
        assert "flow.flograph" in text      # and not "File not saved yet"
        assert "Running" not in text
    assert "Élan" in web and "-98,765.25" in web and "<img" in web
    assert "Élan" in pdf and "-98,765.25" in pdf
    assert colours(flow.folder / "Weekly.pdf") > 2


def test_the_page_is_the_one_the_window_saves(flow, qtbot):
    from flograph.ui.report.node_export import ReportNodeExporter
    saver = flow.report(sales_page(flow), "HTML", path="there.html")
    assert flow.run().returncode == 0
    there = (flow.folder / "there.html").read_text(encoding="utf-8")

    graph = serialization.load(flow.path, flow.registry)
    here = flow.folder / "here.html"
    graph.set_param(saver.id, "path", str(here))
    engine = ExecutionEngine(graph)
    app_facts.set_provider(graph, lambda: app_facts.of_engine(
        engine, str(flow.path)))
    exporter = ReportNodeExporter(engine)
    with qtbot.waitSignal(engine.run_finished, timeout=60000):
        engine.run_all()
    exporter.close()

    def said(text):
        text = re.sub(r"<(style|script).*?</\1>", "", text, flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
        # another run, so it took another while and may end a minute later
        return re.sub(r"[\d.]+ (ms|s|min)\b|\b\d\d:\d\d\b", "then", text)

    assert "1,181,012.25" in said(there)
    assert said(there) == said(here.read_text(encoding="utf-8"))


def test_two_at_once_save_each_their_own(flow, monkeypatch):
    """With other values it is another report, and two schedules may well say
    seven o'clock."""
    monkeypatch.setenv("FLOGRAPH_USER_DIR", flow.env["FLOGRAPH_USER_DIR"])
    flow.variables("region = East")
    flow.step("Words", text="This is ${region}")
    flow.report(flow.page("![[Words]]"), path="${region}")
    flow.save()
    regions = ["North", "South"]
    going = [subprocess.Popen(
        [sys.executable, "-m", "flograph", "run", str(flow.path),
         "--unattended", "--var", f"region={region}"], env=flow.env,
        cwd=flow.folder, stdout=subprocess.DEVNULL) for region in regions]
    assert [process.wait() for process in going] == [0, 0]
    assert sorted(path.name for path in flow.folder.glob("*.html")) == [
        "North.html", "South.html"]
    for region in regions:
        text = (flow.folder / f"{region}.html").read_text(encoding="utf-8")
        assert re.findall(r"This is (\w+)", text) == [region]
    records = {run.values["region"]: run for run in runlog.runs(flow.path)}
    assert sorted(records) == regions
    for region, run in records.items():
        assert [os.path.basename(wrote.path) for wrote in run.wrote] == [
            f"{region}.html"]


def test_a_web_chart_is_drawn(flow):
    """By Chromium, which has to be taken down in the right order after it:
    the exit code and the last line are what a schedule goes by."""
    pytest.importorskip("PySide6.QtWebEngineWidgets")
    pytest.importorskip("plotly")
    flow.add("flograph.viz.show_plotly", "Chart", flow.table(*SALES),
             kind="bar", x="region", y="revenue")
    flow.report(flow.page("# Chart\n\n![[Chart]]\n"), "PDF")
    result = flow.run()
    assert result.returncode == 0, result.stderr
    # Chromium may say something of its own as it goes: "[812:812:1227/09..."
    said = [line for line in result.stderr.strip().splitlines()
            if not re.match(r"\[\d+:", line)]
    assert said[-1] == "3/3 nodes completed"
    assert colours(flow.folder / "Weekly.pdf")


@pytest.mark.parametrize("form", ["HTML", "PDF"])
def test_a_report_without_one_of_its_charts_is_not_saved(flow, form):
    """The page that draws the charts was too slow. A schedule goes by the
    exit code, and nobody is there to see the gap."""
    pytest.importorskip("PySide6.QtWebEngineWidgets")
    pytest.importorskip("plotly")
    flow.add("flograph.viz.show_plotly", "Chart", flow.table(*SALES),
             kind="bar", x="region", y="revenue")
    flow.report(flow.page("# Chart\n\n![[Chart]]\n"), form)
    result = flow.in_python(
        "import sys\n"
        "from plotly.basedatatypes import BaseFigure\n"
        "from flograph.engine.headless import main\n"
        "from flograph.ui.report import plotly_snapshot\n"
        "plotly_snapshot.LOAD_TIMEOUT_MS = 1\n"
        "del BaseFigure.to_image\n"        # kaleido, where there is one
        "sys.exit(main(sys.argv[1:]))\n")
    assert result.returncode == 1, result.stderr
    assert "“Chart” could not be drawn" in result.stderr
    assert not list(flow.folder.glob("Weekly.*"))


def test_a_page_that_ends_in_a_chart_is_saved(flow):
    """The line after the chart is an empty one. To look for words in it kept
    Qt busy for good or crashed it, in some runs and not in others."""
    page = sales_page(flow, "\n\nMore\n" * 40 + "\n![[Plot]]\n")
    flow.report(page, "PDF")
    result = flow.in_python(
        "import sys\n"
        "from PySide6.QtGui import QTextDocument\n"
        "from flograph.core.page_setup import PageSetup\n"
        "from flograph.engine.headless import main\n"
        "code = main(sys.argv[1:])\n"
        "from flograph.ui.report.export import page_count\n"
        "document = QTextDocument()\n"
        "document.setHtml('<p>one</p>' * 99 + '<p></p>')\n"
        "assert page_count(document, PageSetup()) > 1\n"
        "sys.exit(code)\n")
    assert result.returncode == 0, result.stderr
    assert "1,181,012.25" in words(flow.folder / "Weekly.pdf")


LOADED = """
import sys, flograph
flograph.run(sys.argv[1])
print("LOADED", sorted({name for name in sys.modules
                        if name in ("PySide6.QtWidgets", "PySide6.QtGui")}))
"""


@pytest.mark.parametrize("what", ["no report", "Markdown", "switched off",
                                  "bypassed"])
def test_a_run_that_draws_nothing_loads_no_widgets(flow, what):
    page = flow.page("# Words\n\n![[Answer]]\n")
    flow.step("Answer", text="42")
    if what != "no report":
        saver = flow.report(page, "Markdown" if what == "Markdown" else "HTML")
        if what == "switched off":
            flow.graph.set_active(saver.id, False)
        elif what == "bypassed":
            flow.graph.set_bypassed(saver.id, True)
    result = flow.in_python(LOADED)
    assert result.returncode == 0, result.stderr
    assert "LOADED []" in result.stdout
    assert (flow.folder / "Weekly.md").exists() == (what == "Markdown")
    assert not (flow.folder / "Weekly.html").exists()


def test_without_fonts_it_says_so(flow):
    """Every letter would have been a black box, and the run a success."""
    flow.report(flow.page("# Words"), "PDF")
    result = flow.in_python(
        "import sys\n"
        "from flograph.ui.report import node_export\n"
        "class NoFonts:\n"
        "    families = staticmethod(lambda *args: [])\n"
        "node_export.QFontDatabase = NoFonts\n"
        "from flograph.engine.headless import main\n"
        "sys.exit(main(sys.argv[1:]))\n")
    assert result.returncode == 1
    assert "[Save PDF] FAILED: there are no fonts here" in result.stderr
    assert not (flow.folder / "Weekly.pdf").exists()


def test_a_report_is_of_the_moment_its_run_began(flow, monkeypatch):
    """The one that was due at 23:58 is done after midnight, and the next
    day's was saved over it."""
    began = {clock.BEGAN: "2026-12-26T23:58:00"}
    flow.report(flow.page("# Words"), "Markdown", path="{page} {datetime}")
    result = flow.run(env=began)
    assert result.returncode == 0, result.stderr
    assert (flow.folder / "Weekly 2026-12-26 23-58-00.md").exists()
    monkeypatch.setenv(*began.popitem())
    assert page_setup.today() == datetime(2026, 12, 26).strftime("%d %B %Y")


TWICE = """
import os, sys, flograph
def its_own():
    return os.getcwd(), {name: os.environ.get(name) for name in
                         ("MPLBACKEND", "FLOGRAPH_USER_DIR")}
before = its_own()
for project in sys.argv[1:]:
    flograph.run(project)
    print("AS BEFORE" if its_own() == before else its_own())
"""


def test_one_program_can_run_several(flow, registry):
    """Qt can draw with one application in a process and with no other. And the
    program keeps its folder and its settings."""
    flows = [flow]
    for name in ("second", "third"):
        folder = flow.folder.parent / name
        folder.mkdir()
        flows.append(Flow(registry, folder))
    flows[0].step("Plain", text="42")           # needs none of it
    for each in flows[1:]:
        each.report(sales_page(each), "PDF",
                    path=str(each.folder / "Weekly.pdf"))
        each.save()
    result = flow.in_python(TWICE, *(str(each.path) for each in flows[1:]))
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("AS BEFORE") == 3
    for each in flows[1:]:
        assert "1,181,012.25" in words(each.folder / "Weekly.pdf")


def test_a_program_that_can_not_draw_is_told(flow):
    flow.report(flow.page("# Words"), "PDF")
    result = flow.in_python(
        "import sys\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "app = QCoreApplication([])\n"
        "from flograph.engine.headless import main\n"
        "code = main(sys.argv[1:])\n"
        "assert QCoreApplication.instance() is app\n"
        "sys.exit(code)\n")
    assert result.returncode == 1
    assert "[Save PDF] FAILED: nothing here can draw a report" in result.stderr


def test_what_waits_to_be_asked_is_in_the_report_as_it_was(flow, qtbot):
    """The step under the frame doesn't run, and its saved result is what the
    page shows."""
    from flograph.engine import cache_persistence
    asked = flow.step("Answer", text="42")
    flow.frame("By hand", asked, manual=True)
    flow.report(flow.page("It is ![[Answer]].\n"), "HTML")
    engine = ExecutionEngine(flow.graph)
    with qtbot.waitSignal(engine.run_finished, timeout=30000):
        engine.run_to(asked.id)
    cache_persistence.write_project(
        flow.path, cache_persistence.plan_project_save(
            flow.graph, engine.cache, engine.history))
    result = flow.run(save=False)
    assert result.returncode == 0, result.stderr
    assert 'the frame "By hand", which runs only when asked' in result.stderr \
        or "runs only when asked, so its saved result is used" in result.stderr
    assert "42" in (flow.folder / "Weekly.html").read_text(encoding="utf-8")


def test_a_failure_above_leaves_the_old_report(flow):
    page = flow.page("It is ![[Answer]].\n")
    flow.step("Answer", script=BOOM)
    flow.report(page, "HTML")
    (flow.folder / "Weekly.html").write_text("last week's")
    assert flow.run().returncode == 1
    assert (flow.folder / "Weekly.html").read_text() == "last week's"


PYPLOT = """
NODE = {"label": "Pyplot", "category": "Test", "version": "1.0",
        "inputs": [], "outputs": [("out", "any")], "exclusive": True}
def run(ctx):
    import matplotlib.pyplot as plt
    figure = plt.figure()
    figure.gca().plot([1, 2])
    figure.canvas.draw()
    ctx.log("drawn with " + plt.get_backend().lower())
    plt.close(figure)
    return {"out": 1}
"""


@pytest.mark.parametrize("own, used", [(None, "agg"), ("svg", "svg")])
def test_a_step_with_pyplot_opens_no_window(flow, own, used):
    """On Windows it ended the whole process, without a word."""
    flow.step("Mine", script=PYPLOT)
    result = flow.run(env={"MPLBACKEND": own} if own else {})
    assert result.returncode == 0, result.stderr
    assert f"drawn with {used}" in result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux can have no "
                    "display, and the runner chooses for it")
def test_linux_without_a_display_draws_all_the_same(flow):
    flow.report(flow.page("# Words"), "PDF")
    result = flow.in_python(LOADED + "from PySide6.QtGui import "
                            "QGuiApplication\n"
                            "print(QGuiApplication.platformName())")
    assert result.returncode == 0, result.stderr
    assert "offscreen" in result.stdout
