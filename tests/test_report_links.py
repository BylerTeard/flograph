"""Links in a report page (N7).

A Note's `[Costs](page:Costs)` went to that page, but a report page is
drawn as paper, and the paper took no clicks at all — web links included.
The preview now maps a click back into the document and hit-tests it
there. On paper and in HTML a `page:` link goes nowhere, so there it is
set as the plain words.
"""
import re

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPalette

from flograph.core.page_setup import PageSetup
from flograph.ui.report.export import body_rect, printable_points
from flograph.ui.report.html import CSS_TEMPLATES, report_html
from flograph.ui.report.preview import PagedPreview, link_tooltip
from flograph.ui.report.fragments import fragments
from flograph.ui.report.render import PAPER_LINK, render_body

BODY = ("[the costs](page:Costs) and [the site](https://example.com)\n\n"
        "Some more words.\n")


@pytest.fixture(autouse=True)
def _app(qapp):
    return qapp


def nothing(ref, port):
    return None, "", ""


@pytest.fixture
def preview(qtbot):
    widget = PagedPreview()
    qtbot.addWidget(widget)
    widget.resize(700, 900)
    widget.show()
    return widget


def _links(document) -> dict:
    """Each link's href -> its words."""
    found = {}
    block = document.begin()
    while block.isValid():
        pieces = block.begin()
        while not pieces.atEnd():
            fragment = pieces.fragment()
            href = fragment.charFormat().anchorHref()
            if href:
                found[href] = found.get(href, "") + fragment.text()
            pieces += 1
        block = block.next()
    return found


def _on_screen(preview, href, setup) -> QPointF:
    """The viewport point over the first letters of the link `href` — the
    forward mapping, worked out here independently of `document_point`."""
    document = preview.document()
    layout = document.documentLayout()
    block = document.begin()
    while block.isValid():
        pieces = block.begin()
        while not pieces.atEnd():
            fragment = pieces.fragment()
            if fragment.charFormat().anchorHref() == href:
                line = block.layout().lineForTextPosition(
                    fragment.position() - block.position())
                top = layout.blockBoundingRect(block).top()
                x = line.cursorToX(fragment.position() - block.position())
                x = x[0] if isinstance(x, tuple) else x
                point = QPointF(x + 3, top + line.y() + line.height() / 2)
                body = body_rect(printable_points(setup), setup)
                page = int(point.y() // body.height())
                sheet = preview._sheet_rect(page + (1 if setup.cover else 0))
                scale = preview.zoom()
                return QPointF(
                    sheet.left() + (body.left() + point.x()) * scale,
                    sheet.top() + (body.top() + point.y()
                                   - page * body.height()) * scale)
            pieces += 1
        block = block.next()
    raise AssertionError(f"no link {href!r} in the document")


class TestThePreviewFollowsLinks:

    def test_a_page_link_is_found_under_the_pointer(self, preview):
        setup = PageSetup()
        preview.set_report(render_body(BODY, nothing, page_links=True).document,
                           setup)
        at = _on_screen(preview, "page:Costs", setup)
        assert preview.link_at(at) == "page:Costs"
        assert preview.link_at(_on_screen(preview, "https://example.com",
                                          setup)) == "https://example.com"

    def test_clicking_it_fires(self, preview, qtbot):
        setup = PageSetup()
        preview.set_report(render_body(BODY, nothing, page_links=True).document,
                           setup)
        at = _on_screen(preview, "page:Costs", setup).toPoint()
        with qtbot.waitSignal(preview.link_activated) as fired:
            qtbot.mouseClick(preview.viewport(), Qt.LeftButton, pos=at)
        assert fired.args == ["page:Costs"]

    def test_a_click_off_the_words_does_not(self, preview, qtbot):
        setup = PageSetup()
        preview.set_report(render_body(BODY, nothing, page_links=True).document,
                           setup)
        fired = []
        preview.link_activated.connect(fired.append)
        # the desk to the left of the sheet, and the top margin of the paper
        sheet = preview._sheet_rect(0)
        for point in (QPointF(2, sheet.top() + 40),
                      QPointF(sheet.left() + 60, sheet.top() + 4)):
            assert preview.link_at(point) == ""
            qtbot.mouseClick(preview.viewport(), Qt.LeftButton,
                             pos=point.toPoint())
        assert fired == []

    def test_a_link_on_a_later_page_and_after_a_cover(self, preview):
        """The page offset and the cover are both in the mapping."""
        setup = PageSetup(cover=True)
        body = "One\n\n\\pagebreak\n\n[the costs](page:Costs) on page two\n"
        preview.set_report(render_body(body, nothing, page_links=True).document,
                           setup)
        assert preview.page_count() == 2
        at = _on_screen(preview, "page:Costs", setup)
        assert preview._sheet_rect(2).contains(at)
        assert preview.link_at(at) == "page:Costs"
        # the cover is not the document
        cover = preview._sheet_rect(0)
        assert preview.document_point(cover.center()) is None

    def test_resting_on_a_link_says_where_it_goes(self):
        assert link_tooltip("page:Sales%20North") == \
            "Go to the page “Sales North”"
        assert link_tooltip("https://example.com") == "https://example.com"
        assert link_tooltip("") == ""


class TestOnPaperItIsTheWords:

    def test_a_printed_page_link_is_plain_text(self):
        document = render_body(BODY, nothing).document
        links = _links(document)
        assert "page:Costs" not in links
        assert links.get("https://example.com") == "the site", \
            "a web link still works on paper and in HTML"
        assert "the costs and the site" in document.toPlainText()

    def test_and_the_preview_keeps_it(self):
        links = _links(render_body(BODY, nothing, page_links=True).document)
        assert links.get("page:Costs") == "the costs"

    def test_the_html_has_no_dead_link(self):
        html = report_html(render_body(BODY, nothing))
        assert "page:" not in html
        assert "the costs" in html

    def test_one_in_a_table_cell_too(self):
        body = "| where | n |\n| - | - |\n| [costs](page:Costs) | 2 |\n"
        document = render_body(body, nothing).document
        assert "page:Costs" not in _links(document)
        assert "costs" in document.toPlainText()

    def test_it_prints_on_the_same_pages(self):
        """Only the underline and colour go, so paper breaks where the
        preview does."""
        body = "\n\n".join(f"[page {i}](page:P{i}) " + "words " * 80
                           for i in range(12))
        setup = PageSetup()
        size = body_rect(printable_points(setup), setup)
        counts = []
        for links in (True, False):
            document = render_body(body, nothing, page_links=links).document
            document.setPageSize(size.size())
            counts.append(document.pageCount())
        assert counts[0] == counts[1] > 1


class TestTheirColour:
    """A page is white paper, whoever makes it: a run while flograph is closed
    has the colours of Windows, and dark ones have pale links."""

    BODY = ("See [the **big** site](https://example.com) or a@b.example, and "
            '<a href="https://c.example" style="color:#aa0000">this</a>.\n\n'
            "| a |\n|---|\n| [in a table](https://d.example) |\n\n"
            "```columns\n[beside](https://e.example)\n---\nWords\n```\n")

    @pytest.fixture(params=["#99ebff", "#5a3fd0"], ids=["dark", "light"])
    def window(self, qapp, request):
        before = qapp.palette()
        palette = QPalette(before)
        palette.setColor(QPalette.Link, QColor(request.param))
        qapp.setPalette(palette)
        yield request.param
        qapp.setPalette(before)

    def colours(self, **options) -> dict:
        document = render_body(self.BODY, nothing, **options).document
        found, block = {}, document.begin()
        while block.isValid():
            for piece in fragments(block):
                if piece.charFormat().isAnchor():
                    colour = piece.charFormat().foreground().color().name()
                    found.setdefault(colour, []).append(piece.text().strip())
            block = block.next()
        return found

    @pytest.mark.parametrize("paper", [True, False])
    def test_is_one_that_is_read_on_white(self, window, paper):
        assert self.colours(paper=paper) == {
            PAPER_LINK: ["the", "big", "site", "a@b.example", "in a table",
                         "beside"],
            "#aa0000": ["this"]}

    def test_on_a_dark_card_it_is_the_window_s(self, window):
        assert window in self.colours(header_fill="#333333")

    def test_the_page_s_own_css_goes_before_it(self, window):
        """On the web page it stood on each link, where no theme could reach
        it: a dark one had dark links."""
        html = report_html(render_body(self.BODY, nothing), "R",
                           custom_css="a { color: #123456; }")
        assert window not in html and "color:#aa0000" in html
        assert f"color:{PAPER_LINK}" not in html
        assert html.index(f"a {{ color: {PAPER_LINK}; }}") < html.index(
            "a { color: #123456; }")

    def test_a_page_without_a_link_has_no_rule_for_one(self):
        assert PAPER_LINK not in report_html(render_body("Words", nothing))

    @pytest.mark.parametrize("name", ["Midnight", "Terminal", "Aurora"])
    def test_a_dark_page_that_is_printed_has_dark_ones(self, name):
        html = report_html(render_body(self.BODY, nothing), "R",
                           custom_css=CSS_TEMPLATES[name])
        printed = html[html.rindex("@media print"):]
        assert re.search(r"^  a, [^{]*\{ color: #111 !important; \}", printed,
                         re.M)
