"""A Show Plot in a report is drawn at the size its card is set to.

A viewer that shows a matplotlib figure leaves it at its own size: a card on
the canvas, a tile, the inspector. The picture in a report had the shape of
whichever had shown it last, and in a run without a window the one the step's
script starts from.
"""
import pytest

from flograph.core import Graph, NodeInstance, parse_spec
from flograph.engine.cache import OutputCache
from flograph.ui.report.render import plot_size, render_report

pytest.importorskip("matplotlib")

OWN = """
NODE = {"label": "Mine", "category": "Test", "card": "figure", "inputs": [],
        "outputs": [("figure", "figure")]}
PARAMS = [{"name": "width", "type": "int", "default": 900},
          {"name": "height", "type": "int", "default": 300}]
def run(ctx):
    return {}
"""


def a_figure():
    from matplotlib.figure import Figure
    figure = Figure(figsize=(7, 4.5), layout="tight")
    figure.add_subplot().plot([1, 2, 3], [2, 4, 9])
    return figure


@pytest.fixture
def plot(registry):
    graph, cache = Graph(), OutputCache()
    node = graph.add_node(registry.instantiate("flograph.viz.show_plot"))
    graph.set_label(node.id, "Plot")
    figure = a_figure()
    cache.set(node.id, {"figure": figure}, 0.1)
    graph.mark_clean(node.id)
    return graph, cache, node, figure


def picture(graph, cache, body="![[Plot]]", scale=2.0):
    made = render_report(body, graph, cache, image_scale=scale)
    assert not made.problems
    return made.images[0]


def shape(image):
    return image.width() / image.height()


def show(qtbot, figure, width, height, ratio=1.0):
    from flograph.ui.inspector.figure_view import FigureView
    view = FigureView()
    qtbot.addWidget(view)
    view.set_render_ratio(ratio)
    view.resize(width, height)
    view.set_figure(figure)
    view.show()
    return view


def test_whatever_has_shown_it_the_picture_is_the_same(qtbot, plot):
    graph, cache, node, figure = plot
    never = picture(graph, cache)
    inches, dpi = tuple(figure.get_size_inches()), figure.get_dpi()
    assert inches == (7, 4.5)           # and it is left as it was
    views = []
    for width, height, ratio in ((300, 700, 1.0), (1200, 300, 2.5)):
        views.append(show(qtbot, figure, width, height, ratio))
        before = tuple(figure.get_size_inches()), figure.get_dpi()
        assert before != (inches, dpi)
        assert picture(graph, cache) == never
        assert (tuple(figure.get_size_inches()), figure.get_dpi()) == before


def test_it_follows_the_settings_of_the_card(plot):
    graph, cache, node, _figure = plot
    usual = shape(picture(graph, cache))
    graph.set_param(node.id, "width", 900)
    graph.set_param(node.id, "height", 300)
    wide = shape(picture(graph, cache))
    assert wide > 3 > 2.5 > usual > 1.5
    # drawn smaller, more fits on the card
    graph.set_param(node.id, "scale", 50)
    assert picture(graph, cache).height() > 0
    assert plot_size(node)[0] > 1700


def test_that_is_what_the_card_shows(qtbot, plot, registry):
    from PySide6.QtGui import QUndoStack

    from flograph.ui.canvas import NodeGraphScene
    graph, _cache, node, figure = plot
    graph.set_param(node.id, "width", 700)
    graph.set_param(node.id, "height", 500)
    scene = NodeGraphScene(graph, QUndoStack(), registry=registry)
    item = scene.node_items[node.id]
    item.set_figure(figure)
    item._figure_view.layout().activate()
    canvas = item._figure_view._canvas
    qtbot.waitUntil(lambda: canvas.width() > 600)
    width, height = plot_size(node)
    assert width == canvas.width()
    # the row of buttons is as high as the system's font makes it
    assert abs(height - canvas.height()) < 40


def test_a_shape_asked_for_on_the_page_still_counts(plot):
    graph, cache, _node, figure = plot
    assert shape(picture(graph, cache, "![[Plot|ratio=4:1]]")) \
        == pytest.approx(4, rel=0.02)
    assert tuple(figure.get_size_inches()) == (7, 4.5)


def test_it_is_as_sharp_on_paper_from_a_small_card(plot):
    graph, cache, node, _figure = plot
    big = picture(graph, cache).width()
    graph.set_param(node.id, "width", 300)
    assert picture(graph, cache).width() == pytest.approx(big, rel=0.02)


def test_the_figure_of_any_other_step_keeps_its_own_size(plot):
    graph, cache, _node, _figure = plot
    mine = graph.add_node(NodeInstance.create(parse_spec(OWN, "test.mine")))
    cache.set(mine.id, {"figure": a_figure()}, 0.1)
    graph.mark_clean(mine.id)
    assert plot_size(mine) is None
    assert shape(picture(graph, cache, "![[Mine]]")) \
        == pytest.approx(7 / 4.5, rel=0.01)


@pytest.mark.parametrize("title, why", [
    ("Margin $2.1m (12%), last year $1.9m", "Write \\$ where"),
    ("Too large", "Matplotlib says: Unable to allocate 4 GiB"),
])
def test_one_that_cant_be_drawn_is_a_problem(plot, monkeypatch, title, why):
    """The page said "Figure(700x450)", and Save Report saved it."""
    graph, cache, _node, figure = plot
    figure.axes[0].set_title(title)
    if title == "Too large":
        def draw(*args, **kwargs):
            raise MemoryError("Unable to allocate 4 GiB")
        monkeypatch.setattr(figure, "draw", draw)
    made = render_report("![[Plot]]", graph, cache, image_scale=2.0)
    assert made.problems == ["“Plot” could not be drawn"]
    text = made.document.toPlainText()
    assert "This chart could not be drawn" in text and why in text
    assert "Figure(" not in text and not made.images


def test_a_dollar_sign_with_a_stroke_before_it_is_one(plot):
    """What the page advises works."""
    graph, cache, _node, figure = plot
    figure.axes[0].set_title("Margin \\$2.1m (12%), last year \\$1.9m")
    picture(graph, cache)
