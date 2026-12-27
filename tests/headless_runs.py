"""Flows for the tests of `flograph run`, and a way to run them as it does: in
a process of their own, with a user folder of their own."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from flograph.core import Frame, Graph, dates, serialization
from flograph.core.graph import Page

#: Hands on what it has been given, or what it is set to.
STEP = """
NODE = {"label": "Step", "category": "Test", "version": "1.0",
        "inputs": [("value", "any", {"optional": True})],
        "outputs": [("out", "any")]}
PARAMS = [{"name": "text", "type": "string", "default": ""}]
def run(ctx, value=None):
    ctx.log(f"has {ctx.params['text'] or value}")
    return {"out": ctx.params["text"] or value}
"""

BOOM = """
NODE = {"label": "Boom", "category": "Test", "version": "1.0",
        "inputs": [("value", "any", {"optional": True})],
        "outputs": [("out", "any")]}
def run(ctx, value=None):
    raise RuntimeError("deliberate failure")
"""


def ran(result) -> list[str]:
    """The labels of the STEPs that ran, in order."""
    return re.findall(r"^\[(.+?)\] has ", result.stdout, re.M)


def ran_by_the_log(record) -> list[str]:
    """The same of a run with a record: what a step says is only in its log."""
    return re.findall(r"^[\d:]+ \[(.+?)\] has ",
                      record.log.read_text(encoding="utf-8"), re.M)


def environment(user_dir, **more) -> dict[str, str]:
    env = {**os.environ, "FLOGRAPH_USER_DIR": str(user_dir),
           "FLOGRAPH_SCHEDULER": "off", "FLOGRAPH_KEYS": "file",
           "PYTHONIOENCODING": "utf-8"}     # as `Flow.run` reads it
    env.pop("MPLBACKEND", None)
    env.update(more)
    return env


class Flow:
    """A project in a folder of its own, and what a run of it says."""

    def __init__(self, registry, folder):
        self.registry, self.folder = registry, folder
        self.graph = Graph()
        self.graph.set_date_order(dates.DAY)    # or each run remarks on it
        self.path = folder / "flow.flograph"
        self.record = folder / "runs" / "one.jsonl"
        self.env = environment(folder / "user")

    def add(self, type_id, label="", above=None, port=None, script=None,
            **params):
        node = self.graph.add_node(self.registry.instantiate(type_id))
        if script is not None:
            self.graph.set_code(node.id, script)
        self.graph.set_label(node.id, label or node.label)
        for name, value in params.items():
            self.graph.set_param(node.id, name, value)
        if above is not None:
            self.graph.connect(above.id, above.spec.outputs[0].name, node.id,
                               port or node.spec.inputs[0].name)
        return node

    def step(self, label, above=None, script=STEP, **params):
        return self.add("flograph.scripting.python_script", label, above,
                        script=script, **params)

    def text_file(self, label="Letter", text="hello", path="letter.txt",
                  **params):
        return self.add("flograph.io.write_text", label,
                        self.add("flograph.input.text", f"{label} text",
                                 value=text), path=path, **params)

    def variables(self, text, label="Settings"):
        return self.add("flograph.util.variables", label, assignments=text)

    def table(self, columns, rows, label="Sales"):
        return self.add("flograph.io.table", label, data=json.dumps(
            {"version": 2, "rows": [list(map(str, row)) for row in rows],
             "columns": [{"name": n, "type": t} for n, t in columns]}))

    def page(self, body, title="Weekly"):
        page = Page(id=title.lower(), title=title, kind="report", body=body)
        self.graph.add_page(page)
        return page

    def report(self, page, form="HTML", path=None, label=None, **params):
        kind, setting = (("save_report_markdown", {}) if form == "Markdown"
                         else ("save_report", {"format": form}))
        return self.add(f"flograph.io.{kind}", label or f"Save {form}",
                        page=page.id, path=path or "{page}", **setting,
                        **params)

    def frame(self, title, *nodes, **flags):
        frame = self.graph.add_frame(Frame(id=title, title=title, **flags))
        self.graph.frame_holds[frame.id] = [node.id for node in nodes]
        return frame

    def save(self):
        serialization.save(self.graph, self.path)
        return self.path

    def run(self, *args, save=True, env=None, cwd=None, python=(), **options):
        if save:
            self.save()
        return subprocess.run(
            [sys.executable, *(python or ("-m", "flograph", "run",
                                          str(self.path))), *args],
            cwd=cwd or self.folder, env={**self.env, **(env or {})},
            capture_output=True, timeout=300,
            **{"encoding": "utf-8", **options})

    def in_python(self, code, *args, **options):
        """Run this code instead of the command, with the project as its first
        argument."""
        return self.run(str(self.path), *args, python=("-c", code), **options)
