"""What a line of a document is made of.

Asked for the first piece of an empty line, Qt reads what isn't there: it
never comes back, or it crashes. So nobody asks a line for a piece of itself
except from here.
"""
from __future__ import annotations

from typing import Iterator

from PySide6.QtGui import QTextBlock, QTextFragment


def fragments(line: QTextBlock) -> Iterator[QTextFragment]:
    """Each run of text or picture in one format: none for an empty line."""
    at = line.begin()
    while not at.atEnd():
        fragment = at.fragment()
        if fragment.isValid():
            yield fragment
        at += 1
