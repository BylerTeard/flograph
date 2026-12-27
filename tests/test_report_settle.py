"""Numbers, dates and codes stay on one line on paper and on the web page, and
a table stays on its page (ui/report/settle.py).

What is asked of paper is asked of the laid-out page: how many lines a value
took, where a word was broken, how wide a table came out. Nothing here depends
on which letters the machine has."""
import datetime as dt
import functools
import random
import re

import pytest

pd = pytest.importorskip("pandas")

from PySide6.QtGui import (QFont, QFontInfo, QTextOption,  # noqa: E402
                           QTextTable)

from flograph.core import Graph, NodeRegistry, Page  # noqa: E402
from flograph.core.page_setup import PageSetup  # noqa: E402
from flograph.core.table_format import style_payload  # noqa: E402
from flograph.core.table_html import frame_to_html, one_line  # noqa: E402
from flograph.engine.cache import OutputCache  # noqa: E402
from flograph.ui.report import settle  # noqa: E402
from flograph.ui.report.export import page_count, pdf_bytes  # noqa: E402
from flograph.ui.report.html import report_html  # noqa: E402
from flograph.ui.report.preview import (  # noqa: E402
    paginate, paginate_in_background)
from flograph.ui.report.render import render_card, render_report  # noqa: E402

pytestmark = pytest.mark.usefixtures("qapp")

UPRIGHT, SIDEWAYS = PageSetup(), PageSetup(landscape=True)

COLUMNS = {
    "Region": ["North East", "South West", "Midlands", "Scotland"],
    "Account manager": ["Priya Shah", "Tom Okonkwo-Baxter", "Lena Fischer",
                        "Al Reid"],
    "Invoice": ["INV-2026-00412", "INV-2026-00413", "INV-2026-01007",
                "INV-2026-11893"],
    "Invoice date": pd.to_datetime(["2026-10-04", "2026-11-19", "2026-12-01",
                                    "2026-12-22"]),
    "Net revenue": [1240311.25, 610992.5, 88032.75, 12345678.9],
    "Cost of sales": [-812200.1, 402117.0, 51000.55, -9876543.21],
    "Margin": [428111.15, 208875.5, 37032.2, 2469135.69],
    "Orders": [412, 233, 300, 12001],
    "Change": ["+12.4%", "-3.1%", "+0.7%", "-101.9%"],
    "Phone": ["+44 20 7946 0991", "+44 161 496 0002", "+44 121 496 0133",
              "+44 131 496 0777"],
    "Last paid": ["4 October 2026", "19 Nov 2026", "1 Dec 2026",
                  "22 December 2026"],
    "Status": ["Paid", "Part paid", "Overdue", "Paid"],
    "Budget 2026": [1300000.0, 600000.0, 90000.0, 12000000.0],
    "Budget 2027": [1400000.0, 700000.0, 95000.0, 13000000.0],
    "Notes": ["Paid late twice this year, call before the next order", "none",
              "Ask for the signed form", "Monthly review with the director"],
}


def table_of(columns: int, times: int = 1):
    frame = pd.DataFrame({name: COLUMNS[name]
                          for name in list(COLUMNS)[:columns]})
    return pd.concat([frame] * times, ignore_index=True)


@functools.cache
def builtins() -> NodeRegistry:
    registry = NodeRegistry()
    registry.load_builtins()
    return registry


class Flow:
    """A flow with results in it, to write a page about."""

    def __init__(self) -> None:
        self.registry = builtins()
        self.graph, self.cache = Graph(), OutputCache()

    def add(self, type_id: str, label: str, outputs: dict, **params):
        node = self.graph.add_node(self.registry.instantiate(type_id))
        self.graph.set_label(node.id, label)
        for name, value in params.items():
            self.graph.set_param(node.id, name, value)
        self.cache.set(node.id, outputs, 0.0)
        self.graph.mark_clean(node.id)
        return node

    def table(self, frame, rules: str = "", label: str = "Sales", **shown):
        style = style_payload({"format_rules": rules, "hide": "", **shown})
        self.add("flograph.viz.show_table", label,
                 {"table": frame, "style": style})
        return self

    def card(self, label: str, value, **params):
        output = self.registry.get("flograph.viz.card").outputs[0].name
        self.add("flograph.viz.card", label, {output: value}, **params)
        return self

    def paper(self, body: str = "![[Sales]]", setup=UPRIGHT) -> "Paper":
        return Paper(render_report(body, self.graph, self.cache, setup=setup),
                     setup)

    def web(self, body: str = "![[Sales]]", setup=UPRIGHT, **more) -> str:
        rendered = render_report(body, self.graph, self.cache, setup=setup,
                                 live=True)
        return report_html(rendered, "Page", setup, **more)


class Paper:
    """A page as it is laid out for the PDF."""

    def __init__(self, rendered, setup=UPRIGHT) -> None:
        self.rendered, self.document = rendered, rendered.document
        self.width = setup.body_width_points()
        paginate(self.document, setup)
        self.layout = self.document.documentLayout()

    def blocks(self) -> list:
        found, block = [], self.document.begin()
        while block.isValid():
            if block.text().strip("\ufffc\u00a0 "):
                found.append(block)
            block = block.next()
        return found

    def block(self, text: str):
        return next(b for b in self.blocks()
                    if b.text().replace("\u200b", "").strip() == text)

    def tables(self) -> list:
        return [f for f in self.document.rootFrame().childFrames()
                if isinstance(f, QTextTable)]

    def size(self, text: str) -> float:
        """How large `text` is on the paper, in points: one to a dot of the
        page, which is as wide as the paper is in points."""
        font = self.block(text).begin().fragment().charFormat().font()
        return font.pointSizeF() * QFontInfo(QFont("sans-serif", 72)
                                             ).pixelSize() / 72

    def is_whole(self) -> None:
        """Every value on one line, every word in one piece, every table
        within the page."""
        broken, cut = [], []
        for block in self.blocks():
            lines = block.layout()
            if lines.lineCount() > 1 and one_line(block.text()):
                broken.append(block.text())
            for index in range(1, lines.lineCount()):
                at, text = lines.lineAt(index).textStart(), block.text()
                before = text[:at].rstrip("\u200b")
                if before[-1:].isalnum() and text[at].isalnum():
                    cut.append(f"{before}|{text[at:]}")
        assert broken == [] and cut == []
        for table in self.tables():
            assert self.layout.frameBoundingRect(table).width() <= self.width

    def loses_nothing(self, *texts) -> None:
        """Whatever it looks like, all of it is on the paper."""
        for block in self.blocks():
            if "\ufffc" in block.text():
                continue
            for line in map(block.layout().lineAt,
                            range(block.layout().lineCount())):
                room = min(line.width(), self.width - line.x())
                assert line.naturalTextWidth() <= room + 1, block.text()
                ends = (self.layout.blockBoundingRect(block).left()
                        + line.x() + line.naturalTextWidth())
                assert ends <= self.width + 1, block.text()
        for table in self.tables():
            assert self.layout.frameBoundingRect(table).width() <= (
                self.width + settle.MAY_GO)
        assert settle.cut_off(self.document) == []
        words = self.document.toPlainText().replace("\u200b", "")
        for text in texts:
            assert text in words


def nothing_fits(monkeypatch) -> None:
    """Tables as wide as they like, and nobody to put it right."""
    monkeypatch.setattr(settle.Settler, "_width", lambda *_: 1.0)
    monkeypatch.setattr(settle, "_too_wide", lambda *_: [])


def words(table) -> list:
    """The column names of a laid-out table."""
    return [table.cellAt(0, column).firstCursorPosition().block().text()
            for column in range(table.columns())]


class TestWhatStaysOnOneLine:
    @pytest.mark.parametrize("text", [
        "1,240,311.25", "-9,876,543.21", "£12,345,678.90", "+12.4%", "1 240",
        "2026-10-04", "2026-10-04 08:30:00", "22/12/2026", "4 October 2026",
        "22 December 2026", "Dec 2026", "INV-2026-00412", "+44 20 7946 0991",
        "AB12 3CD", "12 kg", "Q4 2026"])
    def test_a_number_a_date_or_a_code(self, text):
        assert one_line(text)

    @pytest.mark.parametrize("text", [
        "", "Paid", "North East", "12 people came", "Room 4 upstairs",
        "Tom Okonkwo-Baxter", "GB29 NWBK 6016 1331 9268 19"])
    def test_and_words_do_not(self, text):
        assert not one_line(text)


class TestATableOnPaper:
    @pytest.mark.parametrize("setup", [UPRIGHT, SIDEWAYS],
                             ids=["upright", "sideways"])
    @pytest.mark.parametrize("columns", [4, 8, 12, 15])
    def test_nothing_in_it_is_broken(self, columns, setup):
        page = Flow().table(table_of(columns)).paper(setup=setup)
        page.is_whole()
        assert page.rendered.problems == []

    def test_one_that_fits_is_as_large_as_it_was(self):
        page = Flow().table(table_of(3)).paper("Words\n\n![[Sales]]")
        assert page.size("Midlands") == page.size("Words")
        assert page.rendered.advice == []

    def test_one_that_does_not_gets_smaller_and_no_smaller_than_needed(self):
        flow = Flow().table(table_of(5), label="Five")
        flow.table(table_of(6), label="Six")
        page = flow.paper("Words\n\n![[Five]]")
        five, normal = page.size("INV-2026-00412"), page.size("Words")
        six = flow.paper("![[Six]]").size("INV-2026-00412")
        assert six < five <= normal

    def test_a_very_wide_one_is_set_in_parts(self):
        """The first column in each, and every other column once."""
        frame = pd.concat([table_of(15), table_of(15).add_suffix(" 2")],
                          axis=1)
        page = Flow().table(frame).paper()
        page.is_whole()
        parts = [words(table) for table in page.tables()]
        assert len(parts) > 1
        assert {part[0] for part in parts} == {"Region"}
        assert sum((part[1:] for part in parts), []) == list(frame.columns)[1:]
        assert {table.rows() for table in page.tables()} == {5}
        assert page.size("INV-2026-00412") >= settle.SMALLEST_PT - 0.01

    def test_and_its_writer_is_told_as_advice(self):
        """Save Report refuses a page with a problem, and this is none."""
        rendered = Flow().table(table_of(15)).paper().rendered
        (said,) = rendered.advice
        assert said.startswith("“Sales” is too wide for its place on the "
                               "paper, so it is set in ")
        assert rendered.problems == [] and rendered.out_of_date == []

    def test_the_page_s_own_list_calls_it_a_suggestion(self, qtbot,
                                                       monkeypatch):
        from PySide6.QtGui import QUndoStack

        from flograph.engine import ExecutionEngine
        from flograph.ui.report import ReportPage
        from flograph.ui.report.layout_job import wait_idle
        flow = Flow().table(table_of(15))
        engine = ExecutionEngine(flow.graph)
        engine.cache = flow.cache
        flow.graph.add_page(Page(id="p1", title="R", kind="report",
                                 preview_mode="pages",
                                 body="# Report\n\n![[Sales]]\n"))
        stack = QUndoStack()
        page = ReportPage(flow.graph, engine, stack, "p1")
        qtbot.addWidget(page)
        page.show()
        try:
            qtbot.waitUntil(lambda: page.problem_list() != [], timeout=60000)
            (said,) = page.problem_list()
            assert (said.severity, said.line) == ("advice", 3)
            assert page._problems_bar._summary() == "1 suggestion"
            nothing_fits(monkeypatch)
            page.refresh_preview()
            (said,) = page.problem_list()
            assert said.severity == "error"
            assert "its right side is cut off" in said.message
        finally:
            page.dispose()
            wait_idle()

    @pytest.mark.parametrize("shown", [
        {"rules": '"Net revenue", "Cost of sales", Margin heading "Money"'},
        {"mode": "grouped", "group_by": "Region", "totals": "sum"}],
        ids=["headings over headings", "groups"])
    def test_merged_cells_stay_one_table(self, shown):
        """They can't be cut into parts, so the text gets as small as it
        must."""
        page = Flow().table(table_of(15), **shown).paper()
        page.is_whole()
        assert len(page.tables()) == 1
        # which of the two depends on how wide the machine's letters are
        (said,) = [*page.rendered.advice, *page.rendered.unreadable]
        assert "very small" in said or "too small to read" in said

    def test_the_number_beside_a_bar_is_in_the_page_s_letters(self):
        page = Flow().table(table_of(8), "Orders bar blue").paper()
        page.is_whole()

        def letters(text):
            return page.block(text).begin().fragment().charFormat().font()

        assert letters("12001").families() == letters("Midlands").families()
        assert letters("12001").pixelSize() == letters("Midlands").pixelSize()

    def test_a_total_is_whole(self):
        frame = table_of(8).assign(Margin=lambda t: t["Margin"] * 1e6)
        page = Flow().table(frame, "total sum\nMargin format £,.2f").paper()
        page.is_whole()
        assert any(b.text().count(",") == 4 for b in page.blocks())

    def test_a_web_address_may_be_cut(self):
        address = ("https://example.org/reports/2026/quarter_four/regional/"
                   "northeast/" + "summary" * 12)
        frame = pd.DataFrame({"Page": [address], "Read": [12001]})
        page = Flow().table(frame).paper(f"See {address}\n\n![[Sales]]")
        assert page.tables()
        for table in page.tables():
            assert (page.layout.frameBoundingRect(table).width() <= page.width)
        for block in page.blocks():
            for index in range(block.layout().lineCount()):
                line = block.layout().lineAt(index)
                assert line.naturalTextWidth() <= page.width

    @pytest.mark.parametrize("contacts", [
        ["christopher.featherstonehaugh@beta-west-facilities.example",
         "anna.larsson@northwind-traders.example",
         "purchase.department@stmaryhospital.example", "orders@fjord.example"],
        ["株式会社東京電力ホールディングス東北支店営業部",
         "INV-2026-00412-A-77-X9", "北京", "東京"],
        ["https://shop.example.com/catalogue/2026/office/chairs/mesh",
         "22 December 2026 08:30", "4 October 2026", "Chair_v3.pdf"]],
        ids=["e-mail", "Japanese", "links"])
    def test_a_column_that_breaks_at_other_places_than_spaces(self, contacts):
        """The widest cell of a column is the one that can be narrowed the
        least, and not the one with the longest word."""
        frame = table_of(14)[["Region", "Phone", "Status", "Orders",
                              "Net revenue"]].assign(Contact=contacts)
        self.is_on_the_paper(Flow().table(frame).paper())

    def is_on_the_paper(self, page) -> None:
        for table in page.tables():
            assert page.layout.frameBoundingRect(table).width() <= page.width
        assert page.rendered.problems == []
        for block in page.blocks():     # and no word leaves its cell
            for line in map(block.layout().lineAt,
                            range(block.layout().lineCount())):
                assert line.naturalTextWidth() <= line.width() + 1, block.text()

    @pytest.mark.parametrize("seed", range(4))
    def test_no_table_loses_its_right_side(self, seed):
        """Tables of all sorts of columns, held together at random."""
        some = random.Random(seed)

        def letters(most):
            return "".join(some.choices("abcdeilmnorstuwWM", k=some.randint(
                2, most)))

        kinds = {
            "Customer": lambda: " ".join(letters(14) for _ in range(3)),
            "E-mail": lambda: f"{letters(20)}.{letters(20)}@{letters(20)}.eu",
            "Link": lambda: "https://" + "/".join(
                letters(20) for _ in range(4)),
            "Name": lambda: "東京電力ホールディングス"[:some.randint(1, 13)],
            "Check": lambda: f"{some.getrandbits(256):064x}",
            "Code": lambda: f"INV-2026-{some.randint(0, 99999):05d}",
            "Net": lambda: some.uniform(-1e7, 1e9),
            "Cost": lambda: some.uniform(-1e4, 1e4),
            "Orders": lambda: some.randint(0, 99999),
        }
        above = "Net > 0 => icon ✓ green above\nCost > 0 => bold"
        for number in range(15):
            columns = some.sample(list(kinds), some.randint(3, 8))
            frame = pd.DataFrame({name: [kinds[name]() for _ in range(8)]
                                  for name in columns})
            shown = {} if number % 3 else {
                "mode": "grouped", "group_by": columns[0], "totals": "sum"}
            self.is_on_the_paper(Flow().table(
                frame, above * (number % 2), **shown).paper())

    #: Long, and with places in it where a reader expects a break.
    ADDRESS = "christopher.featherstonehaugh@beta-west-facilities.example.com"

    def lines_of(self, page, beginning) -> list:
        block = next(b for b in page.blocks()
                     if b.text().startswith(beginning))
        lines = map(block.layout().lineAt, range(block.layout().lineCount()))
        return [block.text()[line.textStart():][:line.textLength()]
                .replace("\u200b", "").strip() for line in lines]

    def test_an_address_stays_whole_where_there_is_room(self):
        frame = pd.DataFrame({"E-mail": [self.ADDRESS, "a@b.example"],
                              "Orders": [1, 2]})
        page = Flow().table(frame).paper(
            f"Write to {self.ADDRESS}\n\n![[Sales]]")
        assert page.block(self.ADDRESS)
        assert page.block(f"Write to {self.ADDRESS}")

    def test_and_breaks_after_a_mark_where_there_is_none(self):
        frame = pd.DataFrame({
            **{name: ["1,240,311.25"] * 2 for name in "ABCDE"},
            "E-mail": [self.ADDRESS, "a@b.example"]})
        page = Flow().table(frame).paper()
        self.is_on_the_paper(page)
        *lines, last = self.lines_of(page, "christopher")
        assert lines and "".join([*lines, last]) == self.ADDRESS
        assert all(line[-1] in "@.-" for line in lines)

    def test_what_has_no_such_place_is_cut_all_the_same(self):
        frame = pd.DataFrame({
            **{name: ["1,240,311.25"] * 2 for name in "ABCDE"},
            "Checksum": ["9f86d081884c7d65" * 4] * 2})
        page = Flow().table(frame).paper("![[Sales]]\n\n" + "w" * 200)
        self.is_on_the_paper(page)
        assert len(self.lines_of(page, "9f86")) > 1
        assert len(self.lines_of(page, "wwww")) > 1

    def test_an_icon_above_the_value(self):
        """It has a line of its own, and makes the value no wider: the sum of
        the group is the widest."""
        frame = pd.DataFrame({"Region": ["North", "South"] * 4, **{
            f"Net {number}": [9999999.99] * 8 for number in range(8)}})
        self.is_on_the_paper(Flow().table(
            frame, "Net* > 0 => icon ✓ green above", mode="grouped",
            group_by="Region", totals="sum").paper())

    def test_one_that_is_too_wide_all_the_same_is_a_problem(self,
                                                            monkeypatch):
        """Nothing is left out in silence: the PDF of such a page is not
        saved (node_export), and the page's own list says it."""
        flow = Flow().table(table_of(8))
        problems = []
        pdf_bytes(flow.paper().document, problems=problems)
        assert problems == []
        nothing_fits(monkeypatch)
        for body in ("![[Sales]]", "```columns\nWords\n---\n![[Sales]]\n```"):
            problems = []
            pdf_bytes(flow.paper(body).document, problems=problems)
            (said,) = problems
            assert said.startswith("The table “Region…” is wider than the paper")

    def test_a_table_typed_on_the_page(self):
        row = "| " + " | ".join(["1,240,311.25"] * 14) + " |\n"
        page = Flow().paper(row + "|" + "---|" * 14 + "\n" + row)
        page.is_whole()
        (said,) = page.rendered.advice
        assert "1,240,311.25" in said


class TestWhatAnEmbedAskedFor:
    def test_scale_is_the_size_it_starts_from(self):
        flow = Flow().table(table_of(3))
        small = flow.paper("![[Sales|scale=0.7]]").size("Midlands")
        assert small < flow.paper().size("Midlands")

    def test_width_is_the_room_it_has(self):
        page = Flow().table(table_of(6)).paper("![[Sales|width=60%]]")
        page.is_whole()
        for table in page.tables():
            wide = page.layout.frameBoundingRect(table).width()
            assert wide <= page.width * 0.6

    def test_fit_counts_all_the_parts(self):
        """The rows that fit are the ones that fit in every part, and the line
        about the rest is under the last."""
        page = Flow().table(table_of(15, 7)).paper("Words\n\n![[Sales|fit]]")
        page.is_whole()
        tables = page.tables()
        assert len(tables) > 1
        assert len({table.rows() for table in tables}) == 1
        assert 1 < tables[0].rows() < 29
        assert page.document.pageCount() == 1
        note = next(b for b in page.blocks() if "of 28 rows" in b.text())
        assert note.position() > tables[-1].lastPosition()

    def test_height_keeps_to_its_height(self):
        page = Flow().table(table_of(15, 7)).paper("![[Sales|height=300]]")
        page.is_whole()
        high = sum(page.layout.frameBoundingRect(table).height()
                   for table in page.tables())
        assert high <= 300


class TestSideBySide:
    BODY = ("```columns\n# ![[Revenue]]\nRevenue\n---\n# ![[Cost]]\n"
            "Cost of sales, before the year end\n---\n# ![[Orders]]\nOrders\n"
            "---\n# ![[Best]]\nBest day\n```\n\nWords")

    def page(self, body: str = BODY) -> Paper:
        flow = Flow().table(table_of(7))
        flow.card("Revenue", 12345678.9, format=",.2f")
        flow.card("Cost", -9876543.21, format=",.2f")
        flow.card("Orders", 12001, format=",d")
        flow.card("Best", "22 December 2026")
        return flow.paper(body)

    def test_headlines_are_whole_and_alike(self):
        page = self.page()
        page.is_whole()
        sizes = {page.size(text) for text in (
            "12,345,678.90", "-9,876,543.21", "12,001", "22 December 2026")}
        assert len(sizes) == 1
        assert self.page("# ![[Orders]]").size("12,001") > sizes.pop()

    def test_what_is_under_them_keeps_its_size(self):
        page = self.page()
        assert page.size("Orders") == page.size("Words")

    def test_a_headline_with_room_keeps_its_size(self):
        alone = self.page("# ![[Orders]]").size("12,001")
        beside = self.page("```columns\n# ![[Orders]]\n---\nWords\n```")
        assert beside.size("12,001") == alone

    def test_an_empty_heading_harms_nothing(self):
        page = self.page("```columns\n#\n\n# ![[Revenue]]\n---\n#\n---\n"
                         "# ![[Cost]]\n---\n# ![[Best]]\n```")
        page.is_whole()

    def test_a_table_in_a_column_fits_the_column(self):
        page = self.page("```columns 2 1\n![[Sales]]\n---\nWords, "
                         "22 December 2026\n```")
        page.is_whole()
        (columns,) = page.tables()
        assert columns.childFrames()


    @pytest.mark.parametrize("value", [
        "# 1,240,311.25", "## £12,345,678.90", "**1,240,311.25**",
        "# 22 December 2026", "# [22 December 2026](https://a.example)",
        "# 🎉 610,992.50 `net`"])
    def test_the_more_of_them_the_smaller(self, value):
        """And never refused. A size of its own on the paragraph is what Qt
        didn't look at: they stayed as large as the text."""
        text = re.sub(r"[#*\[`]|\]\(.*", "", value).strip()
        sizes = []
        for columns in range(2, 9):
            page = self.page("```columns\n" + "\n---\n".join(
                [value] * columns) + "\n```")
            page.loses_nothing(text)
            sizes.append(page.size(text))
        assert sizes[0] > sizes[3] >= sizes[-1]
        # as far as they can be read
        assert min(sizes) >= settle.SMALLEST_PT - 0.01


class TestWhatIsStillTooWide:
    """The last step: what all the rest was a little wrong for may break
    anywhere, as it could before. Nothing is cut off and nothing refused."""
    CHECKSUM = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    PATH = (r"C:\Users\anna.larsson\Documents\Finance\2026\Regional reports"
            r"\sales_final_v3_northeast_and_midlands_2026_december.xlsx")

    WORDS = (CHECKSUM, PATH, "wWmM" * 40, "東京電力" * 30,
             "christopher.featherstonehaugh@beta-west-facilities-and-more.eu")

    @pytest.mark.parametrize("code", [False, True], ids=["plain", "code"])
    @pytest.mark.parametrize("before", [
        "", "- ", "1. one\n    - ", "> ", "# ", "## 🎉🎉 ", "**Sum**: "])
    def test_a_long_word_in_the_text(self, before, code):
        body = "\n\nWords\n\n".join(
            f"{before}`{word}`" if code else before + word.replace(
                "\\", "\\\\").replace("_", r"\_") for word in self.WORDS)
        Flow().paper(body).loses_nothing(*self.WORDS)

    @pytest.mark.parametrize("columns", [2, 3, 4, 5])
    @pytest.mark.parametrize("before", ["- ", "> ", "**Due** "])
    def test_dates_and_codes_beside_each_other(self, before, columns):
        """In a list or a quote there is less room than the column has."""
        texts = ("22 December 2026", "+44 20 7946 0991", "£12,345,678.90",
                 "INV-2026-00412", "1,240,311.25 EUR")
        one = "\n\n".join(f"{before}**{text}**" for text in texts)
        page = Flow().paper("```columns\n" + "\n---\n".join(
            [one] * columns) + "\n```")
        page.loses_nothing(*texts)

    def test_they_break_at_a_space_first(self):
        page = Flow().paper("```columns\n" + "\n---\n".join(
            ["- 22 December 2026"] * 5) + "\n```")
        page.loses_nothing("22 December 2026")

    @pytest.mark.parametrize("space", ["\u00a0", "\u202f"])
    @pytest.mark.parametrize("columns", [2, 4, 5])
    @pytest.mark.parametrize("before", ["- ", "- Due ", "> ", "# ", ""])
    def test_a_space_that_does_not_break(self, before, columns, space):
        """French and Swedish write one in an amount, and so does Excel. Where
        there is no room for all of it, that is where it breaks."""
        texts = [text.replace(" ", space) for text in (
            "1 240 311,25 €", "22 décembre 2026", "+33 1 44 55 66 77")]
        one = "\n\n".join(before + text for text in texts)
        page = Flow().paper("```columns\n" + "\n---\n".join(
            [one] * columns) + "\n```")
        page.loses_nothing()
        if columns < 4:         # a word with room of its own is left whole
            assert "décembre" in page.document.toPlainText()

    def test_a_line_that_was_pasted_with_such_spaces(self):
        page = Flow().paper("\u00a0".join(["livraison"] * 30))
        page.loses_nothing("livraison livraison")

    def test_a_table_under_a_point_of_a_list(self):
        """It begins further to the right, and has that much less room."""
        flow = Flow().table(table_of(6))
        for body in ("- one\n\n  ![[Sales]]\n\n- two",
                     "- one\n    - deep\n\n      ![[Sales]]\n\n      more",
                     "1. ![[Sales]]", "- one\n\n  ![[Sales|rows=3]]\n\n- two",
                     "- one\n\n  ![[Sales|height=200]]\n\n- two"):
            page = flow.paper(body)
            page.is_whole()
            page.loses_nothing("INV-2026-00412")
            assert page.rendered.problems == []

    @pytest.mark.parametrize("body", [
        "![[Sales]]", "```columns 1 3\nWords\n---\n![[Sales]]\n```",
        "- one\n\n  ![[Sales]]\n\n- two"])
    @pytest.mark.parametrize("shown", [
        {}, {"mode": "grouped", "group_by": "Region", "totals": "sum"},
        {"rules": "Orders bar blue\nMargin > 0 => icon ✓ green above"}],
        ids=["plain", "groups", "bars"])
    def test_a_table_that_was_measured_wrongly(self, monkeypatch, body, shown):
        monkeypatch.setattr(settle.Settler, "_width", lambda *_: 1.0)
        page = Flow().table(table_of(9), **shown).paper(body)
        page.loses_nothing("Midlands", "INV-2026-00412", "2,469,135.69")

    def test_what_fits_is_left_as_it_is(self):
        flow = Flow().table(table_of(6))
        page = flow.paper("# Words\n\n- 22 December 2026\n\n![[Sales]]")
        assert "\u200b" not in page.document.toPlainText()
        assert page.block("22 December 2026").blockFormat().nonBreakableLines()

    def test_the_preview_and_the_pdf_break_alike(self):
        body = f"- `{self.CHECKSUM}`\n\n" * 30
        documents = [Flow().paper(body).document for _ in range(2)]
        pages = [paginate(documents[0], UPRIGHT),
                 paginate_in_background(documents[1], UPRIGHT),
                 page_count(documents[0], UPRIGHT)]
        assert len(set(pages)) == 1
        assert len({d.toPlainText() for d in documents}) == 1

    def test_fit_counts_the_lines_of_a_long_word(self):
        """It was one line when the room for the table was measured."""
        flow = Flow().table(table_of(4, 30))
        page = flow.paper(f"- `{self.CHECKSUM * 9}`\n\nWords\n\n![[Sales|fit]]")
        page.loses_nothing(self.CHECKSUM * 9)
        assert page.document.pageCount() == 1

    def test_words_that_are_cut_off_all_the_same_are_a_problem(self,
                                                               monkeypatch):
        nothing_fits(monkeypatch)
        monkeypatch.setattr(settle.Settler, "_may_cut",
                            lambda self, html, *_, **__: html)
        (said,) = settle.cut_off(Flow().paper(f"# {'w' * 200}").document)
        assert said.startswith("The text “www")
        assert "cut off" in said

    @pytest.mark.parametrize("beside", ["![[Plot]]", "Some words"])
    def test_charts_beside_each_other(self, beside):
        """A picture can't be broken. What to do is said in words, and not by
        the sign that stands for a picture."""
        from matplotlib.figure import Figure
        figure = Figure(figsize=(6, 4))
        figure.add_subplot().plot([1, 3, 2])
        flow = Flow()
        kind = flow.registry.get("flograph.viz.show_plot")
        flow.add(kind.type_id, "Plot",
                 {port.name: figure for port in kind.outputs})
        page = flow.paper("```columns\n" + "\n---\n".join(
            [beside, *["![[Plot]]"] * 7]) + "\n```")
        (said,) = settle.cut_off(page.document)
        assert said.startswith("The charts or texts side by side are wider "
                               "than the paper")
        assert "\ufffc" not in said and "Put fewer in one row" in said


class TestDates:
    MOMENTS = pd.to_datetime(["2026-10-04", None, "2026-12-22"])

    def html(self, dates, **more):
        return frame_to_html(pd.DataFrame({"Due": dates, "Paid": [1, 2, 3]}),
                             **more)

    def test_a_column_of_dates_says_no_time(self):
        html = self.html(self.MOMENTS)
        assert "<td>2026-10-04</td><td" in html and "00:00" not in html
        assert "nan" not in html.lower() and "nat" not in html.lower()

    def test_a_column_with_a_time_in_it_keeps_every_time(self):
        """Also when the one with a time is further down than the table
        shows."""
        moments = self.MOMENTS.insert(3, pd.Timestamp("2026-12-24 08:30"))[
            [0, 2, 3]]
        assert "2026-10-04 00:00:00" in self.html(moments)
        assert "2026-10-04 00:00:00" in self.html(moments, max_rows=1)

    @pytest.mark.parametrize("held", [
        [pd.Timestamp("2026-10-04"), None, pd.Timestamp("2026-12-22")],
        [dt.datetime(2026, 10, 4), None, dt.date(2026, 12, 22)],
    ])
    def test_dates_held_one_by_one(self, held):
        """As own code may hand them on: in a column of any type."""
        html = self.html(pd.Series(held, dtype=object))
        assert "<td>2026-10-04</td><td" in html and "<td>2026-12-22</td>" in html
        assert "00:00" not in html and "nan" not in html.lower()
        for more in (dt.datetime(2026, 12, 24, 8, 30), "soon"):
            html = self.html(pd.Series([held[0], None, more], dtype=object))
            assert "2026-10-04 00:00:00" in html

    def test_two_columns_of_one_name(self):
        frame = pd.concat([pd.Series(pd.to_datetime([one, other]), name=name)
                           for name, one, other in (
                               ("Due", "2026-10-04", "2026-11-04"),
                               ("Due", "2026-10-05", "2026-11-05"),
                               ("Seen", "2026-10-06 00:00", "2026-11-06 07:08"))],
                          axis=1)
        text = Flow().table(frame).paper().document.toPlainText()
        assert "2026-10-04\n2026-10-05\n2026-10-06 00:00:00" in text

    def test_groups_and_totals_too(self):
        page = Flow().table(table_of(8, 2), mode="grouped",
                            group_by="Invoice date", totals="max").paper()
        assert "00:00" not in page.document.toPlainText()
        assert "2026-10-04 (2)" in page.document.toPlainText()

    def test_the_table_itself_is_left_alone(self):
        frame = pd.DataFrame({"Due": self.MOMENTS})
        frame_to_html(frame)
        assert frame["Due"].dtype.kind == "M"


class TestOffThePaper:
    """A card on the canvas is as wide as somebody made it, and scrolls."""

    def card(self, **more):
        flow = Flow()
        table = flow.registry.instantiate("flograph.viz.show_table")
        body = "| " + " | ".join(f"Column{i}" for i in range(20)) + " |\n" \
               + "|" + "---|" * 20 + "\n"
        node = flow.graph.add_node(table)
        return render_card(body, flow.graph, flow.cache, node.id, width=300,
                           **more).document

    def test_a_card_is_not_settled(self):
        wrap = self.card().defaultTextOption().wrapMode()
        assert wrap != QTextOption.WordWrap

    def test_its_pdf_is(self):
        wrap = self.card(paper=True).defaultTextOption().wrapMode()
        assert wrap == QTextOption.WordWrap


class TestTheWebPage:
    def test_a_table_keeps_its_values_on_one_line(self):
        html = Flow().table(table_of(15)).web()

        def paragraph(text) -> str:
            return re.search(rf"<p([^>]*)>(<span[^>]*>)?{re.escape(text)}<",
                             html).group(1)

        for text in ("INV-2026-00412", "2026-10-04", "+44 20 7946 0991"):
            assert "white-space:pre;" in paragraph(text)
        assert "white-space" not in paragraph("North East")

    def test_a_live_table_too(self):
        html = Flow().table(table_of(15)).web("![[Sales|live]]")
        assert "<td nowrap>INV-2026-00412</td>" in html
        assert "<td>North East</td>" in html
        assert 'nowrap>1,240,311.25</td>' in html

    def test_a_headline_may_still_wrap(self):
        """On a phone a held one would run off the side."""
        html = Flow().web("# 22 December 2026\n\n```columns\n"
                          "# 23 December 2026\n---\nWords\n```")
        assert html.count("December 2026") == 2
        assert "white-space:pre;" not in html

    def test_the_number_beside_a_bar_is_in_the_page_s_letters(self):
        html = Flow().table(table_of(8), "Orders bar blue").web()
        assert "12001" in html and "<pre" not in html

    def test_a_wide_table_is_printed_smaller(self):
        """The page measures its tables as it is printed, against the paper:
        A4 less 15 mm each side is 680 dots."""
        html = Flow().table(table_of(15)).web()
        paper = UPRIGHT.body_mm()[0] * 96 / 25.4
        assert f"--fg-paper: {paper:.0f}px" in html
        assert 'addEventListener("beforeprint"' in html
        assert 'addEventListener("afterprint"' in html

    def test_a_page_without_a_table_carries_no_script(self):
        assert "<script" not in Flow().web("# Words\n\nand more")


class TestTheWork:
    def test_a_long_table_is_measured_on_a_few_lines(self, monkeypatch):
        """Laying it out is most of what a report costs, and is done once."""
        filled = []
        fill = settle.fill
        monkeypatch.setattr(settle, "fill", lambda document, html: (
            filled.append(len(html)), fill(document, html)))
        Flow().table(table_of(12, 125)).paper("![[Sales|rows=500]]")
        *measured, page = filled
        assert 0 < sum(measured) < page / 4
