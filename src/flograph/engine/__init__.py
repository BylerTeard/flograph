"""flograph.engine — background execution of the node graph.

May import Qt (QObject/QThreadPool/signals) but never widgets; the GUI-thread
boundary is: workers compute, the ExecutionEngine mutates graph and cache.

The names below are fetched when they are first asked for, so that a module in
here that needs no Qt can be used without any. A scheduled run is looked after
by a small process that reads `engine.runlog` and nothing else of the engine.
"""
from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .cache import CacheEntry, OutputCache, summarize
    from .cache_worker import (CacheLoadRunnable, CacheLoadSignals,
                               CacheSaveRunnable, CacheSaveSignals)
    from .context import CancellationToken, NodeCancelled, RunContext
    from .errors import NodeError, build_node_error
    from .introspect import upstream_columns
    from .scheduler import (ExecutionEngine, RunFlags, build_plan,
                            default_workers, is_exclusive)
    from .worker import NodeRunnable, WorkerSignals

#: the module each name comes from
_FROM = {
    "CacheEntry": "cache", "OutputCache": "cache", "summarize": "cache",
    "CacheLoadRunnable": "cache_worker", "CacheLoadSignals": "cache_worker",
    "CacheSaveRunnable": "cache_worker", "CacheSaveSignals": "cache_worker",
    "CancellationToken": "context", "NodeCancelled": "context",
    "RunContext": "context",
    "NodeError": "errors", "build_node_error": "errors",
    "upstream_columns": "introspect",
    "ExecutionEngine": "scheduler", "RunFlags": "scheduler",
    "build_plan": "scheduler", "default_workers": "scheduler",
    "is_exclusive": "scheduler",
    "NodeRunnable": "worker", "WorkerSignals": "worker",
}

__all__ = list(_FROM)


def __getattr__(name: str):
    if name not in _FROM:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}.{_FROM[name]}"), name)
    globals()[name] = value     # and not asked for here again
    return value
