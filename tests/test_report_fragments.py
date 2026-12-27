"""The pieces a line of a report is made of (`ui.report.fragments`). Qt never
came back from being asked for the first one of an empty line."""
import re
from pathlib import Path

from PySide6.QtGui import QTextDocument

import flograph
from flograph.ui.report.fragments import fragments


def test_each_piece_and_none_of_an_empty_line(qapp):
    document = QTextDocument()
    document.setHtml("<p>One <b>two</b></p><p></p>")
    first, last = document.begin(), document.lastBlock()
    assert [piece.text() for piece in fragments(first)] == ["One ", "two"]
    assert last != first and list(fragments(last)) == []
    assert next(fragments(QTextDocument().begin()), None) is None


def test_nothing_else_asks_a_line_itself():
    package = Path(flograph.__file__).parent
    asking = {path.name for path in package.rglob("*.py") if re.search(
        r"(?<!url)\.fragment\(\)", path.read_text(encoding="utf-8"))}
    assert asking == {"fragments.py"}
