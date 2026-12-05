"""rvdebugger: 3D visualization of concurrent execution flow with Rerun.

Reusable building blocks shared by the scripts in ``examples/``:

* :class:`StepNode` -- a single logged execution step.
* :class:`VisualDebugger` -- logs steps and lock operations as 3D geometry.
* :func:`init_viewer` / :func:`run_simulation` -- viewer and thread helpers.
* :func:`load_chrome_trace` / :func:`replay_trace` -- replay Chrome Trace
  Event Format JSON (viztracer, torch.profiler, ...) in the viewer.
* :func:`instrument` / :func:`uninstrument` / :func:`wrap_lock` /
  :func:`name_lock` -- auto-instrument ``threading`` locks without manual
  markers.
"""

import importlib

from .instrument import instrument, name_lock, uninstrument, wrap_lock
from .model import StepNode

_LAZY_EXPORTS = {
    "VisualDebugger": (".debugger", "VisualDebugger"),
    "init_viewer": (".runtime", "init_viewer"),
    "run_simulation": (".runtime", "run_simulation"),
    "load_chrome_trace": (".trace", "load_chrome_trace"),
    "replay_trace": (".trace", "replay_trace"),
}

__all__ = [
    "StepNode",
    "VisualDebugger",
    "init_viewer",
    "run_simulation",
    "load_chrome_trace",
    "replay_trace",
    "instrument",
    "uninstrument",
    "name_lock",
    "wrap_lock",
]


def __getattr__(name):
    if name in _LAZY_EXPORTS:
        mod_name, attr_name = _LAZY_EXPORTS[name]
        module = importlib.import_module(mod_name, __name__)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
