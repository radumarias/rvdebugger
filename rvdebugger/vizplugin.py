"""VizTracer plugin that enables automatic lock instrumentation.

Usage::

    viztracer --plugins rvdebugger.vizplugin --log_func_args -o trace.json script.py
"""

from .instrument import instrument, is_instrumented, uninstrument

try:
    from viztracer.vizplugin import VizPluginBase as _VizPluginBase
except ImportError:  # pragma: no cover - optional dependency
    class _VizPluginBase:
        """Fallback base class when viztracer is not installed."""


class RVDebuggerLockPlugin(_VizPluginBase):
    """VizTracer plugin that instruments ``threading`` locks on start."""

    def __init__(self, *, include_stdlib=False, log_owner=True):
        self._include_stdlib = include_stdlib
        self._log_owner = log_owner

    def support_version(self):
        """Return the VizTracer version supported by this plugin."""
        return "0.15.0"

    def message(self, m_type, payload):
        """Hook VizTracer lifecycle events/commands to patch and restore locks."""
        payload = payload or {}
        if m_type == "event":
            when = payload.get("when")
            if when == "initialize" or (when == "pre-start" and not is_instrumented()):
                instrument(
                    log_owner=self._log_owner,
                    include_stdlib=self._include_stdlib,
                )
            elif when == "post-stop":
                uninstrument()
        elif m_type == "command":
            if payload.get("cmd_type") == "terminate":
                uninstrument()
                return {"success": True}
        return {}


def get_vizplugin(arg=""):
    """Entry point called by VizTracer ``--plugins rvdebugger.vizplugin``."""
    tokens = arg.split() if isinstance(arg, str) else []
    include_stdlib = "--include-stdlib" in tokens
    log_owner = "--no-owner" not in tokens
    return RVDebuggerLockPlugin(include_stdlib=include_stdlib, log_owner=log_owner)
