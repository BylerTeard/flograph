"""Numbers stay whole on paper, and a table stays on its page.

Left to itself, Qt breaks a line anywhere rather than let it run on. To the
table layout every column is then at least one letter wide, so a table with
more columns than fit gave them all an equal share and broke whatever stood in
them: `1,240,` over `311.25`, `2026-1` over `0-04`, and nothing said so.

So on paper a line breaks at a space or not at all, a number, a date and a
short code (`table_html.one_line`) don't break even there, and when a table is
then too wide for its room something else gives way:

1. the text wraps, which Qt does by itself;
2. the table's text and side padding get smaller, by as much as it takes and
   no more, down to SMALLEST_PT on the paper;
3. the table is set in parts, one under the other, the first column in each. A
   table with merged cells can't be cut like that, and gets smaller still.

A headline in a ```columns block gets smaller, and the others in its row with
it. A word that nothing can hold is broken after a mark in it, if it has one.
After 3 the writer is told, as advice: nothing is missing from the page.

What all that was worked out a little wrong for is seen to when the page is laid
out: `mend` lets it break anywhere, as Qt would have. Only what is too wide even
then is a problem (`cut_off`), and not saved.

All of it is done to the HTML the document is about to be made from, because
laying a long table out is most of what a report costs. A table is measured on
a few lines, its headings and the widest values of each column, laid out in a
document of their own; the page itself is laid out once, as it always was.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from heapq import nlargest
from html import unescape
from itertools import zip_longest

from PySide6.QtCore import QTextBoundaryFinder
# Those that are only ever handed back too: PySide makes a class at its first
# use, and two threads that come to it together crash.
from PySide6.QtGui import (  # noqa: F401
    QAbstractTextDocumentLayout, QFont, QFontInfo, QFontMetricsF, QTextBlock,
    QTextBlockFormat, QTextCursor, QTextFragment, QTextFrame, QTextLayout,
    QTextLength, QTextLine, QTextOption, QTextTable, QTextTableCell,
    QTextTableCellFormat, QTextTableFormat)

from flograph.core.table_html import LONGEST_HELD, one_line
from flograph.ui.emoji_font import with_emoji
from flograph.ui.report.fragments import fragments

#: The smallest a table's text gets before the table is set in parts, in
#: points as they come out on the paper.
SMALLEST_PT = 7.0

#: Letters smaller than this can't be read.
READABLE_PT = 5.0

#: The longest word that is never cut in a table with too little room. A longer
#: one, a web address mostly, may be, or it would run off the paper.
LONGEST_WORD = 40

#: What the body text and a cell's side padding are: REPORT_CSS.
TEXT_PT = 11.0
SIDE_PADDING = 7.0

#: How many times the size of the text Qt sets a heading, by its level.
HEADING_SIZES = {"1": 2.0, "2": 1.5, "3": 1.2}

#: What the line round a table adds to its width.
LINE = 2.0

#: How far a table may run past the edge of its page: the line, and some of the
#: white inside it.
MAY_GO = 3.0

#: What Qt makes of a `<br>`.
LINE_SEPARATOR = "\u2028"

EMPTY = "<td></td>"
ONE_CELL = "<table><tr><td></td></tr></table>"

#: What stands between two parts of one table.
BETWEEN_PARTS = '<p style="margin:0; font-size:4pt;">&nbsp;</p>'

_TAG = re.compile(r"<[^>]*>")
_BREAK = re.compile(r"<br\b[^>]*>", re.I)
_TABLE = re.compile(r"<(/?)table\b[^>]*>", re.I)
_GRID = re.compile(r"<(/?)(table|thead|tr|td|th)\b[^>]*>", re.I)
_BLOCK = re.compile(r"<(p|h[1-6])\b([^>]*)>(.*?)</\1>", re.I | re.S)
_HEADING = re.compile(r"<h([1-6])\b", re.I)
_ASIDE = re.compile(r"\0(\d+)\0")
_LIST = re.compile(r"<[uo]l\b", re.I)
_WORD = re.compile(r"<[^>]*>|[^\s<]{8,}")
#: Where a long word is broken first. After most other marks Qt does by itself,
#: but not at a no-break space, as in 1 240 311 €.
_MARK = re.compile(
    r"(?<=[@._])(?=\w)|(?<=[/-])(?=\d)|(?<=[\u00a0\u2007\u202f])(?=.)")
#: A quick look for a word that may have to be cut, before a whole table is
#: gone through for one.
_VERY_LONG = re.compile(r">[^<]*?[^\s<]{%d}" % (LONGEST_WORD // 2))
_FIXED = re.compile(r' width="([\d.]+)"')
_SIZE = re.compile(r"font-size:([\d.]+)pt")
#: Every size inside a table's cells. What follows makes sure it is in a tag.
_SIZES = re.compile(r'(font-size:|\b(?:width|height)=")([\d.]+)(?=(?:pt|")[^<>]*>)')
_NAMED_SIZE = re.compile(r" ?font-size:[a-z-]+;")
_SIDES = re.compile(r"padding-(?:left|right):([\d.]+)")
_NUMBER = re.compile(r'<table data-fg-table="(\d+)"')
#: What has no place in it to break at: most of a long table.
_PLAIN_NUMBER = re.compile(r"[-+]?[£$€]?[\d.,]+%?")
#: A piece of a line with no place in it to break at, and no picture.
_LETTERS = re.compile(r"(?:[^\s\ufffc\u200b]|[\u00a0\u2007\u202f])+")
#: What is no word: a picture, and the marks a table is found by.
_UNSEEN = dict.fromkeys(map(ord, "\ufffc\u200b\u2060"))


def tables(html: str) -> list:
    """(start, end) of every table in `html` that is in no other."""
    spans, depth, start = [], 0, 0
    for tag in _TABLE.finditer(html):
        if not tag.group(1):
            if depth == 0:
                start = tag.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                spans.append((start, tag.end()))
    return spans


def _text(html: str) -> str:
    return unescape(_TAG.sub("", html)).strip()


def hold(html: str) -> str:
    """A web page's `html` with the numbers, dates and short codes in its
    tables on one line. In what Qt reads, `fill` sees to that."""
    def one(block):
        tag, attributes, inside = block.groups()
        if "white-space" in attributes or not one_line(_text(inside)):
            return block.group(0)
        attributes = (attributes.replace('style="', 'style=" white-space:pre;', 1)
                      if 'style="' in attributes
                      else attributes + ' style="white-space:pre;"')
        return f"<{tag}{attributes}>{inside}</{tag}>"

    out, at = [], 0
    for start, end in tables(html):
        opening = html.index(">", start) + 1
        inside = html[opening:end]
        out += [html[at:opening], hold(inside) if _side_by_side(html[start:opening])
                else _BLOCK.sub(one, inside)]
        at = end
    return "".join(out) + html[at:]


def _side_by_side(opening: str) -> bool:
    """Whether the table that opens so holds no data: a ```columns block, or
    a grid of pictures."""
    return "border-style:none" in opening


@dataclass
class _Table:
    """A table's HTML, taken apart into cells."""
    opening: str
    headings: list = field(default_factory=list)     # [[cell, ...], ...]
    rows: list = field(default_factory=list)
    merged: bool = False

    @classmethod
    def read(cls, html: str) -> "_Table":
        table = cls(html[:html.index(">") + 1])
        rows, depth, cell = table.rows, 0, 0
        for tag in _GRID.finditer(html):
            closing, name = tag.group(1), tag.group(2).lower()
            if name == "table":
                depth += -1 if closing else 1
            elif depth != 1:
                continue
            elif name == "tr":
                if not closing:
                    rows.append([])
            elif name == "thead":
                if closing:
                    table.headings, table.rows = rows, []
                    rows = table.rows
            elif not closing:
                cell = tag.start()
                if "span=" in tag.group(0):
                    table.merged = True
            elif rows:
                rows[-1].append(html[cell:tag.end()])
        return table

    def columns(self) -> tuple:
        """The cells below the headings by column, and the ones that cover
        more than one by which these are: {(the first, how many): [...]}."""
        columns: list = [[] for _ in range(max(map(len, self.rows), default=0))]
        across: dict = {}
        for row in self.rows:
            at = 0
            for cell in row:
                span = _span(cell) if self.merged else 1
                if span > 1:
                    across.setdefault((at, span), []).append(cell)
                elif at < len(columns):
                    columns[at].append(cell)
                at += span
        return columns, across

    def write(self, by: float = 1.0, size: float = TEXT_PT, only=None) -> str:
        """The HTML again, its text (`size` points) and what stands in it `by`
        times as large, with `only` these columns."""
        def lines(rows):
            return "".join(
                "<tr>" + "".join(row if only is None else
                                 [row[i] for i in only if i < len(row)])
                + "</tr>" for row in rows)

        headings = lines(self.headings)
        inside = ((f"<thead>{headings}</thead>" if headings else "")
                  + lines(self.rows))
        if by == 1:
            return f"{self.opening}{inside}</table>"
        name = f"fg-{size * by * 100:.0f}-{by * 100:.0f}"
        style = (f'<style type="text/css">.{name} td {{ '
                 f"font-size:{size * by:.2f}pt; "
                 f"padding-left:{SIDE_PADDING * by:.1f}px; "
                 f"padding-right:{SIDE_PADDING * by:.1f}px; }}</style>")
        inside = _SIZES.sub(
            lambda m: f"{m.group(1)}{float(m.group(2)) * by:.2f}", inside)
        return (f'{style}{self.opening[:-1]} class="{name}">'
                f"{inside}</table>")


def _span(cell: str) -> int:
    found = re.search(r'colspan="(\d+)"', cell[:cell.index(">")])
    return int(found.group(1)) if found else 1


def break_at_words(document) -> None:
    """Have `document` break its lines between words, and nowhere else."""
    option = document.defaultTextOption()
    option.setWrapMode(QTextOption.WordWrap)
    document.setDefaultTextOption(option)


def fill(document, html: str) -> None:
    """Put `html` in `document`, and where that breaks at words
    (`break_at_words`) keep its numbers, dates and codes on one line.

    The HTML can't say so itself: Qt drops `white-space` from HTML that it
    wrote."""
    document.setHtml(html)
    if document.defaultTextOption().wrapMode() != QTextOption.WordWrap:
        return
    whole = QTextBlockFormat()
    whole.setNonBreakableLines(True)
    cursor = QTextCursor(document)
    cursor.beginEditBlock()
    block = document.begin()
    while block.isValid():
        text = block.text()
        if (text and len(text) <= LONGEST_HELD + 2
                and not _PLAIN_NUMBER.fullmatch(text) and one_line(text)):
            cursor.setPosition(block.position())
            cursor.mergeBlockFormat(whole)
        block = block.next()
    cursor.endEditBlock()


# ------------------------------------------------------ the page laid out

def mend(document, lay_out=None) -> None:
    """The last step on paper. Lays `document` out on pages of the size it was
    given, by `lay_out` where that is done in a way of its own. What is too
    wide for its room even now, in the text or in a table, may then break where
    it could before any of this: at a space, after a mark in a word, and at
    last anywhere. What fits stays as it is."""
    lay_out = lay_out or document.pageCount
    lay_out()
    if document.defaultTextOption().wrapMode() != QTextOption.WordWrap:
        return
    free = QTextBlockFormat()
    free.setNonBreakableLines(False)
    for _round in range(8):             # one is hardly ever needed
        held, places = [], set()
        for block, room in _too_wide(document):
            if block.blockFormat().nonBreakableLines():
                held.append(block.position())
            else:
                places.update(_places(block, room))
        if not held and not places:
            return
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position in held:
            cursor.setPosition(position)
            cursor.mergeBlockFormat(free)
        for position in sorted(places, reverse=True):
            cursor.setPosition(position)
            cursor.insertText("\u200b")
        cursor.endEditBlock()
        lay_out()


def _too_wide(document) -> list:
    """(a paragraph, the room it has) for each in a laid-out `document` that
    runs over its room, or makes the table it is in do so."""
    layout, page = document.documentLayout(), document.pageSize().width()
    found = list(_over(_paragraphs(document), page, 1))
    for table in _tables_in(document.rootFrame()):
        found += _too_wide_in(table, page, layout)
    return found


def _paragraphs(document):
    block = document.begin()
    while block.isValid():
        yield block
        block = block.next()


def _beside_tables(document):
    """The paragraphs of the page that are in no table."""
    part = document.rootFrame().begin()
    while not part.atEnd():
        if part.currentBlock().isValid():
            yield part.currentBlock()
        part += 1


def _over(blocks, page: float, by: float):
    """(paragraph, the room it has) for those with a line that is more than
    `by` too wide, on a page of this width: for a word that is wider Qt takes
    the page to be as wide as that."""
    for block in blocks:
        lines = block.layout()
        for line in map(lines.lineAt, range(lines.lineCount())):
            room = line.width()
            if room > page - line.x():
                room = page - _beside(block)
            if line.naturalTextWidth() > room + by:
                yield block, room
                break


def _too_wide_in(table, room: float, layout) -> list:
    """The same in a table, to make it no wider than `room`."""
    over = layout.frameBoundingRect(table).width() - room
    if over <= (1.0 if _is_layout(table) else MAY_GO):
        return []
    cells = {}
    for row in range(table.rows()):
        for column in range(table.columns()):
            cell = table.cellAt(row, column)
            cells.setdefault((cell.row(), cell.column()), cell)
    rooms, found = _rooms(table, cells.values(), over), []
    for (_row, column), cell in cells.items():
        inside = sum(rooms[column:column + cell.columnSpan()])
        part = cell.begin()
        while not part.atEnd():
            frame, block = part.currentFrame(), part.currentBlock()
            if isinstance(frame, QTextTable):
                found += _too_wide_in(frame, inside, layout)
            elif block.isValid():
                has = inside - _beside(block)
                if block.layout().minimumWidth() > has + 0.5:
                    found.append((block, has))
            part += 1
    return found


def _rooms(table, cells, over: float) -> list:
    """How wide what stands in each column may be, for the table to get
    narrower by `over`. In a ```columns block a column has the width it was
    given; in a table of data the widest ones give way first."""
    rooms, given = [0.0] * table.columns(), _given(table)
    for cell in cells:
        column, block = cell.column(), cell.firstCursorPosition().block()
        if cell.columnSpan() > 1 or rooms[column]:
            continue
        if given[column]:
            sides = cell.format().toTableCellFormat()
            rooms[column] = (given[column] - sides.leftPadding()
                             - sides.rightPadding())
        elif block.layout().lineCount():
            rooms[column] = block.layout().lineAt(0).width() + _beside(block)
    if any(given):
        return rooms
    # a data bar is as wide as it is drawn
    bars = {table.cellAt(bar.firstPosition()).column()
            for bar in _tables_in(table)}
    words = [column for column in range(len(rooms)) if column not in bars]
    most = max((rooms[column] for column in words), default=0.0)
    while over > 0 and most > 1:
        most -= 1
        over -= sum(rooms[column] > most for column in words)
    for column in words:
        rooms[column] = min(rooms[column], most)
    return rooms


def _given(table) -> list:
    """The width that each column of a ```columns block was given, or 0."""
    given = (table.format().columnWidthConstraints() if _is_layout(table)
             else [])
    return [width.rawValue() if width.type() == QTextLength.FixedLength
            else 0.0 for width in given] or [0.0] * table.columns()


def _beside(block) -> float:
    """How much of its room a paragraph leaves white, for a list or a quote."""
    lines = block.layout()
    return ((lines.lineAt(0).x() if lines.lineCount() else 0.0)
            + block.blockFormat().rightMargin())


def _places(block, room: float) -> list:
    """Where the words of a paragraph that are wider than `room` may break:
    after the marks in one, or with none left, after the letters that fit."""
    text, lines, places = _units(block.text()), block.layout(), []
    for line in map(lines.lineAt, range(lines.lineCount())):
        start = line.textStart()
        for word in _LETTERS.finditer(text, start, start + line.textLength()):
            letters, first = word.group(0), word.start()

            def fits(begin, end) -> bool:
                return abs(line.cursorToX(first + end)[0]
                           - line.cursorToX(first + begin)[0]) <= room

            if fits(0, len(letters)):
                continue
            breaks = [mark.start() for mark in _MARK.finditer(letters)]
            if not breaks:
                # an accent or a flag stays in one piece
                ends = QTextBoundaryFinder(
                    QTextBoundaryFinder.Grapheme, letters.encode(
                        "utf-16-le", "surrogatepass").decode(
                            "utf-16-le", "replace"))
                begin = before = 0
                while (end := ends.toNextBoundary()) > 0:
                    if before > begin and not fits(begin, end):
                        breaks.append(before)
                        begin = before
                    before = end
            places += [block.position() + first + at for at in breaks]
    return places


def _units(text: str) -> str:
    """`text` with as many letters as Qt counts in it: an emoji is two."""
    if text.isascii():
        return text
    held = text.encode("utf-16-le", "surrogatepass")
    return "".join(map(chr, memoryview(held).cast("H")))


def cut_off(document) -> list:
    """What to say of what is wider than its page in a laid-out `document`,
    after `mend`. What has run past the edge is not on the paper, and nobody
    may see that before it is sent."""
    layout, page = document.documentLayout(), document.pageSize().width()
    said = []

    def width(table) -> float:
        return layout.frameBoundingRect(table).width()

    for table in _tables_in(document.rootFrame()):
        if width(table) <= page + MAY_GO:
            continue
        if _is_layout(table):
            # a ```columns block, as wide as what is in it makes it
            given = _given(table)
            inside = [t for t in _tables_in(table) if width(t) > MAY_GO
                      + given[table.cellAt(t.firstPosition()).column()]]
            if not inside:
                said.append("The charts or texts side by side are wider than "
                            "the paper, so their right side is cut off. Put "
                            "fewer in one row, or choose wider paper (Page "
                            "Setup)")
                continue
            table = max(inside, key=width)
        first = table.firstCursorPosition().block().text()
        said.append(f"The table “{_plain(first)}…” is wider than the paper, so "
                    "its right side is cut off. Choose wider paper (Page "
                    "Setup) or show fewer columns")
    for block, _room in _over(_beside_tables(document), page, MAY_GO):
        text = _plain(block.text())
        if text and "\ufffc" not in block.text():
            said.append(f"The text “{text[:30]}…” is wider than its place on "
                        "the paper, so its end is cut off. Choose wider paper "
                        "(Page Setup), or move it out of its list or quote")
    return said


def _plain(text: str) -> str:
    """The words of `text`, without pictures and what can't be seen."""
    return text.translate(_UNSEEN).strip()


def _tables_in(frame) -> list:
    return [child for child in frame.childFrames()
            if isinstance(child, QTextTable)]


def _is_layout(table) -> bool:
    """Whether a table of the page holds no data: see `_side_by_side`."""
    return table.format().borderStyle() == QTextTableFormat.BorderStyle_None


class Settler:
    """Settles the tables of one page. `document` is an empty one with the
    page's own font and style sheet, to measure in; `html` is the page's;
    `names` are what the embedded tables are called, by the number `numbered`
    gave them."""

    def __init__(self, document, html: str, names=()) -> None:
        break_at_words(document)
        self._document = document
        self._head = html[:html.index(">", html.index("<body")) + 1]
        self._names = names
        self._advice: dict = {}
        self._moved: dict = {}      # by number: see `_indents`
        font = with_emoji(QFont("sans-serif"))      # as REPORT_CSS has it
        font.setPointSizeF(72.0)
        #: the document's units to a point of text: 96 to the inch on a page
        #: counted at 72 makes 11 points print as 14.7
        self._unit = QFontInfo(font).pixelSize() / 72.0
        self._smallest = SMALLEST_PT / self._unit
        font.setPointSizeF(TEXT_PT)
        self._metrics = QFontMetricsF(font)
        self._font, self._bold = font, QFont(font)
        self._bold.setBold(True)
        # by the size a document starts with, and not the text's own
        start = document.defaultFont().pointSizeF() / TEXT_PT
        self._headings = {level: times * start
                          for level, times in HEADING_SIZES.items()}

    def advice(self, readable: bool = True) -> list:
        """What to tell the writer of the page, a line for each table that is
        not in one piece or in small letters, or that nobody can read."""
        return [line for line, can_be_read in self._advice.values()
                if can_be_read == readable]

    def page(self, html: str, width: float) -> str:
        """The whole page, on paper with this much room between the margins."""
        text = len(self._head)
        return html[:text] + self.settle(html[text:], width)

    def settle(self, html: str, room: float) -> str:
        """A part of the page, with everything in it no wider than `room`."""
        text, found = _set_aside(html)
        indents = self._indents(text, found)
        text = self._may_cut(text, room)
        return _put_back(text, [self._table(t, room, indent)
                                for t, indent in zip(found, indents)])

    def _indents(self, text: str, found: list) -> list:
        """How far each of the tables that were in `text` is moved to the
        right, as one under a point of a list is. `fit_tables` hands one in
        again on its own, without its list."""
        numbers = [_NUMBER.match(table) for table in found]
        if not found or not _LIST.search(text):
            return [self._moved.get(number and number.group(1), 0.0)
                    for number in numbers]
        self._document.setHtml(self._head + _ASIDE.sub(ONE_CELL, text))
        moved = [table.format().leftMargin()
                 for table in _tables_in(self._document.rootFrame())]
        if len(moved) != len(found):        # never leave a table out
            return [0.0] * len(found)
        self._moved.update((number.group(1), by)
                           for number, by in zip(numbers, moved) if number)
        return moved

    def _table(self, html: str, room: float, indent: float) -> str:
        if _side_by_side(html[:html.index(">")]):
            return self._layout(html, room)
        return self._data(html, room, indent)

    # ------------------------------------------------- a table of data

    def _data(self, html: str, room: float, indent: float = 0.0) -> str:
        self._advice.pop(self._name(html), None)
        size = _SIZE.search(html)
        size = float(size.group(1)) if size else TEXT_PT
        stated = _FIXED.search(html[:html.index(">")])
        if stated:
            room = min(room, float(stated.group(1)))
        # the line on its right side was off the paper
        room -= LINE
        # its width counts from the left of the page, what is in it does not
        wide, room = room, room - indent
        table, sample, need = self._measured(html, size, wide)
        if need > room and _VERY_LONG.search(html):
            table, sample, need = self._measured(self._may_cut(
                html, room, self._smallest / TEXT_PT, longest=LONGEST_WORD),
                size, wide)
        by, smallest = 1.0, min(1.0, self._smallest / size)
        while need > room and by > smallest:
            by = max(smallest, by * min(0.98, room / need * 0.995))
            need = self._width(sample.write(by, size))
        if need <= room:
            return table.write(by, size)
        by, parts = self._parts(sample, size, smallest, room)
        if parts:
            self._advise(html, f"is set in {len(parts)} parts, one under the "
                               "other")
            return BETWEEN_PARTS.join(
                table.write(by, size, only) for only in parts)
        by = smallest
        while need > room and by > 0.1:
            by *= min(0.98, room / need * 0.995)
            need = self._width(sample.write(by, size))
        points = by * size * self._unit
        if points < READABLE_PT:
            self._advise(html, f"is set in letters of {points:.1f} pt, too "
                               "small to read", readable=False)
        else:
            self._advise(html, "is set in very small letters")
        return table.write(by, size)

    def _measured(self, html: str, size: float, wide: float) -> tuple:
        """(the table, its sample, how wide it is at its narrowest)."""
        table = _Table.read(html)
        table.opening = _FIXED.sub(f' width="{wide:.0f}"', table.opening)
        sample = self._sample(table, size)
        return table, sample, self._width(sample.write())

    def _sample(self, table: _Table, size: float) -> _Table:
        """The table's headings over the widest values of each column: as
        wide as the table at its narrowest."""
        columns, across = table.columns()
        rows = [[EMPTY] * at + [cell] for (at, _span), cells in across.items()
                for cell in self._widest(cells, size)]
        rows += map(list, zip_longest(
            *(self._widest(cells, size) for cells in columns),
            fillvalue=EMPTY))
        return _Table(_FIXED.sub("", table.opening), table.headings, rows,
                      table.merged)

    def _widest(self, cells: list, size: float) -> list:
        """Those of a column's `cells` that can be narrowed the least. Letters
        don't all shrink alike, and what is beside a bar or a mark has more
        round it, so it is the first three of each kind."""
        texts = unescape(_TAG.sub("", _BREAK.sub(
            LINE_SEPARATOR, "\0".join(cells)))).split("\0")
        kinds: dict = {}
        for text, cell in zip(texts, cells):
            bold = "font-weight:7" in cell
            # a bar or a picture has a width of its own
            drawn = (sum(map(float, _FIXED.findall(cell)))
                     if ' width="' in cell else 0.0)
            found = kinds.setdefault((bold, drawn > 0 or "<table" in cell), {})
            found.setdefault((text.strip(), bold, drawn), cell)

        def width(value) -> float:
            text, bold, drawn = value
            return self._narrowest(text, bold) * size / TEXT_PT + drawn

        return [found[value] for found in kinds.values()
                for value in nlargest(3, found, key=width)]

    def _narrowest(self, text: str, bold: bool) -> float:
        """How wide a cell with this text is at its narrowest. Asked of Qt,
        which breaks a line at more places than its spaces."""
        layout = QTextLayout(text, self._bold if bold else self._font)
        option = QTextOption()
        option.setWrapMode(QTextOption.NoWrap if one_line(text)
                           else QTextOption.WordWrap)
        layout.setTextOption(option)
        layout.beginLayout()
        while (line := layout.createLine()).isValid():
            line.setLineWidth(1.0)
        layout.endLayout()
        return layout.minimumWidth()

    def _parts(self, sample: _Table, size: float, smallest: float,
               room: float) -> tuple:
        """(how much smaller, the columns of each part), or no parts when the
        table can't be cut. The text is as large as that many parts allow."""
        if sample.merged:
            return smallest, None
        fewest = self._cut(sample, size, smallest, room)
        if not fewest:
            return smallest, None
        for by in (1.0, 0.9, 0.8, 0.7, 0.6):
            if by <= smallest:
                break
            parts = self._cut(sample, size, by, room)
            if parts and len(parts) == len(fewest):
                return by, parts
        return smallest, fewest

    def _cut(self, sample: _Table, size: float, by: float, room: float):
        widths = self._column_widths(sample.write(by, size))
        room -= widths[0] + LINE
        parts, used = [], room
        for index, width in enumerate(widths[1:], 1):
            if width > room:
                return None
            if used + width > room:
                parts.append([0])
                used = 0.0
            parts[-1].append(index)
            used += width
        return parts

    # ---------------------------------------- a ```columns block, a grid

    def _layout(self, html: str, room: float) -> str:
        """A table that only puts things side by side. Its columns keep their
        widths, and what is in them is settled to those."""
        table = _Table.read(html)
        cells = [cell for row in table.rows for cell in row]
        rooms, openings, texts, asides = [], [], [], []
        for cell in cells:
            opening = cell[:cell.index(">") + 1]
            width = _FIXED.search(opening)
            inner = (float(width.group(1))
                     - sum(map(float, _SIDES.findall(opening)))
                     if width else room)
            text, found = _set_aside(cell[len(opening):cell.rindex("<")])
            rooms.append(inner)
            openings.append(opening)
            texts.append(self._may_cut(text, inner,
                                       heading=self._smallest / TEXT_PT))
            asides.append([self._table(t, inner, indent) for t, indent
                           in zip(found, self._indents(text, found))])
        texts = self._headlines(texts, rooms)
        done = iter([f"{opening}{_put_back(text, found)}</td>"
                     for opening, text, found in zip(openings, texts, asides)])
        rows = [[next(done) for _ in row] for row in table.rows]
        return _Table(table.opening, [], rows).write()

    def _headlines(self, texts: list, rooms: list) -> list:
        """The texts of a row of columns, with the headings of a kind, and the
        numbers in the text, as small as the one with the least room needs."""
        blocks = [(m, room) for text, room in zip(texts, rooms)
                  for m in _BLOCK.finditer(text) if _shrinks(m)]
        by, points = {m.group(1): 1.0 for m, _room in blocks}, {}

        def smaller(match):
            tag, attributes, inside = match.groups()
            if by.get(tag, 1.0) == 1.0 or not _shrinks(match):
                return match.group(0)
            # a paragraph, because Qt sizes a heading by its level whatever
            # size its text says; and the size at each piece of the words,
            # because the style sheet's own is what a paragraph has
            size = f' font-size:{points[tag] * by[tag]:.2f}pt;'
            weight = "400" if tag == "p" else "700"
            attributes = attributes.replace(
                'style="', f'style=" font-weight:{weight};', 1)
            inside = _NAMED_SIZE.sub("", inside).replace(
                '<span style="', f'<span style="{size}')
            return f'<p{attributes}><span style="{size}">{inside}</span></p>'

        # letters don't shrink quite as much as their size says
        for _again in range(4 if blocks else 0):
            self._lay_out("".join(smaller(m) for m, _room in blocks))
            over, block = dict.fromkeys(by, 1.0), self._document.begin()
            for match, room in blocks:
                tag = match.group(1)
                need = block.layout().minimumWidth()
                over[tag] = min(over[tag], room / need if need > room else 1.0)
                first = next(fragments(block), block)
                points.setdefault(tag, first.charFormat().font().pointSizeF())
                block = block.next()
            if min(over.values()) == 1.0:
                break
            for tag in by:
                if over[tag] < 1.0:
                    # one that nobody can read helps nobody: `mend` breaks it
                    by[tag] = max(by[tag] * over[tag] * 0.99, min(
                        1.0, self._smallest / points[tag]))
        return [_BLOCK.sub(smaller, text) for text in texts]

    # ----------------------------------------------------- long words

    def _may_cut(self, html: str, room: float, text: float = 1.0,
                 heading: "float | None" = None,
                 longest: float = math.inf) -> str:
        """`html` with places to break in every word that nothing can hold:
        one with more letters than `longest`, and one too wide for `room` with
        its `text` this many times as large, or its `heading`s. They are where
        a reader expects them, and anywhere in what is too long even then."""
        size = text

        def cut(word):
            plain = unescape(word)
            width = self._metrics.horizontalAdvance(plain) * size
            if width <= room and len(plain) <= longest:
                return word
            step = max(1, min(12, int(len(plain) * room / width * 0.9)))
            return re.sub(r"((?:&#?\w+;|[^\s&]){%d})(?=\S)" % step,
                          "\\1\u200b", word)

        def one(match):
            nonlocal size
            word = match.group(0)
            if word.startswith("<"):
                level = _HEADING.match(word)
                if level:
                    size = heading or self._headings.get(level.group(1), 1.0)
                elif word[:3].lower() == "</h":
                    size = text
                return word
            if word.startswith("@@flograph-"):
                return word                 # a mark of the renderer's own
            if cut(word) == word:
                return word
            return "\u200b".join(map(cut, _MARK.split(word)))

        return _WORD.sub(one, html)

    # ------------------------------------------------------- measuring

    def _lay_out(self, html: str) -> None:
        fill(self._document, self._head + html)
        # as narrow as can be: what is left is what can't be narrower
        self._document.setTextWidth(1.0)
        self._document.documentLayout().documentSize()

    def _only_table(self, html: str) -> QTextTable:
        self._lay_out(html)
        return next(frame for frame in self._document.rootFrame().childFrames()
                    if isinstance(frame, QTextTable))

    def _width(self, html: str) -> float:
        table = self._only_table(html)
        return self._document.documentLayout().frameBoundingRect(table).width()

    def _column_widths(self, html: str) -> list:
        """How wide each column is, by where the text in it begins."""
        table = self._only_table(re.sub(r' align="\w+"', "", html))
        layout = self._document.documentLayout()
        whole = layout.frameBoundingRect(table)
        starts = [layout.blockBoundingRect(
            table.cellAt(0, column).firstCursorPosition().block()).left()
            for column in range(table.columns())]
        ends = starts[1:] + [starts[0] + whole.width()]
        return [end - start for start, end in zip(starts, ends)]

    def _name(self, html: str) -> str:
        number = _NUMBER.match(html)
        if number:
            return f"“{self._names[int(number.group(1))]}”"
        first = _BLOCK.search(html)
        return f"The table “{_text(first.group(3)) if first else ''}…”"

    def _advise(self, html: str, what: str, readable: bool = True) -> None:
        name = self._name(html)
        self._advice[name] = (
            f"{name} is too wide for its place on the paper, so it {what}. "
            "Wider paper (Page Setup) or fewer columns would help.", readable)


def _shrinks(block) -> bool:
    """Whether this block of a column gets smaller: a heading does, and a
    number or date in the text; words wrap."""
    text = _text(block.group(3))
    return bool(text) and (block.group(1) != "p" or one_line(text))


def end_of_parts(html: str, end: int) -> int:
    """Where the table that ends at `end` really ends: after its last part."""
    while html.startswith(BETWEEN_PARTS, end):
        end += tables(html[end:])[0][1]
    return end


def numbered(table: str, number: int) -> str:
    """An embedded table's HTML with its number, for `Settler`'s names."""
    return table.replace("<table ", f'<table data-fg-table="{number}" ', 1)


def _set_aside(html: str) -> tuple:
    """(`html` with a mark where each table was, the tables)."""
    out, found, at = [], [], 0
    for start, end in tables(html):
        out.append(f"{html[at:start]}\0{len(found)}\0")
        found.append(html[start:end])
        at = end
    return "".join(out) + html[at:], found


def _put_back(text: str, found: list) -> str:
    return _ASIDE.sub(lambda m: found[int(m.group(1))], text)
