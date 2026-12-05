"""Automatic happens-before instrumentation of Python's threading primitives.

:func:`instrument` patches the standard library so a running program emits
the happens-before markers :func:`rvdebugger.trace.replay_trace` draws as
arrows, with no hand-written ``log_instant`` calls:

* ``queue.Queue`` (and ``LifoQueue``/``PriorityQueue``) ``put``/``get`` →
  ``SEND <q>#<n>`` / ``RECV <q>#<n>``; each message gets an id, so a
  receive links to the send that enqueued its item, whatever the order;
* ``threading.Condition`` ``notify``/``notify_all``/``wait`` (and so
  ``wait_for``) → ``NOTIFY <cv>`` / ``WAKE <cv>``; ``threading.Event``
  ``set``/``wait`` → the same markers, since an event is a latched condvar;
* ``threading.Thread`` ``start``/``join`` → ``SPAWN <name>`` /
  ``JOIN <name>`` (args carry the native ``tid``, which also names the
  child's lane);
* ``threading.Barrier`` ``wait`` → ``ARRIVE <b>#<round>`` /
  ``DEPART <b>#<round>``, counting the barrier's rounds (a reset starts a
  new one); a wait that breaks or times out has no ``DEPART``.

Primitives are named by :func:`label`; unlabeled ones are named on their
first marker, counting per kind (``queue-1``, ``queue-2``,
``condition-1``, ...). Synchronization the standard library does
internally — the condition inside a ``Queue``, ``Barrier``, ``Event`` or
``Semaphore``, a thread's start-up event — is not reported, so only the
program's own shows up.

Markers go to a *sink*: by default the running viztracer tracer
(``log_instant``), or any ``sink(name, args)`` callable. A sink that
raises is reported as a warning (dropped if warnings are errors); it never
fails the program's own call.

Limitations: ``queue.SimpleQueue`` and other C-implemented primitives, raw
``_thread`` threads, ``multiprocessing`` and asyncio are not covered.
Message ids follow item identity, so the *same* object queued by several
threads at once (a shared ``None`` sentinel, a small int) may be credited
to the wrong sender in a LIFO/priority queue. Sync calls made by a
``Barrier``'s ``action`` callback run inside the barrier and go unreported.
Barrier markers are emitted under the barrier's lock, so a sink must not
wait on that same barrier (it would deadlock).
"""

import itertools
import queue
import sys
import threading
import warnings
from collections import defaultdict, deque
from functools import wraps

_local = threading.local()
_registry_lock = threading.Lock()
_counters = defaultdict(itertools.count)  # kind -> auto-name index
_sink = None
_originals = []  # (owner, attribute, original) to restore on uninstall

# Per-object state lives in attributes on the primitive itself (not weak
# dicts): lookups stay C-level, adding no frames to the trace, and work for
# subclasses that are unhashable.
_NAME = "_rvdebugger_name"
_HIDDEN = "_rvdebugger_hidden"   # stdlib-internal: never reported
_QUEUE = "_rvdebugger_queue"     # [msg id counter, {id(item): deque of ids}]
_ROUND = "_rvdebugger_round"     # barrier's current round (from 1)


def label(obj, name):
    """Name a primitive for its markers (e.g. ``label(queue.Queue(), "jobs")``).

    Returns ``obj`` so it can wrap the constructor call. Only instrumented
    primitives (which all accept attributes) can be labeled.
    """
    with _registry_lock:  # never lose a label to a concurrent auto-name
        try:
            setattr(obj, _NAME, name)
        except AttributeError:
            raise TypeError(f"cannot label a {type(obj).__name__}: only "
                            "instrumented primitives take names") from None
    return obj


def name_of(obj):
    """The marker name of ``obj``: its :func:`label`, else ``<kind>-<n>``."""
    name = getattr(obj, _NAME, None)
    if name is None:
        with _registry_lock:
            name = getattr(obj, _NAME, None)
            if name is None:
                kind = type(obj).__name__.lower()
                name = f"{kind}-{next(_counters[kind]) + 1}"
                setattr(obj, _NAME, name)
    return name


class instrument:  # noqa: N801 - used as a function-style context manager
    """Emit happens-before markers from threading primitives while active.

    ``sink`` receives ``(marker_name, args)`` for every marker; by default
    it is the global viztracer tracer's ``log_instant``, so start the
    tracer first. Patches are process-wide and removed on exit::

        tracer = VizTracer(output_file="trace.json")
        tracer.start()
        with instrument():
            run_workload()
        tracer.stop()
        tracer.save()
    """

    def __init__(self, sink=None):
        self.sink = sink

    def __enter__(self):
        install(self.sink)
        return self

    def __exit__(self, *exc_info):
        uninstall()


def install(sink=None):
    """Patch the threading primitives (see :func:`instrument`)."""
    global _sink
    if _originals:
        raise RuntimeError("rvdebugger.instrument is already installed")
    _sink = sink or _viztracer_sink()
    try:
        for owner, attr, make in _PATCHES:
            original = owner.__dict__[attr]
            _originals.append((owner, attr, original))
            setattr(owner, attr, wraps(original)(make(original)))
    except BaseException:  # all or nothing: never leave half the patches on
        uninstall()
        raise


def uninstall():
    """Restore the original threading primitives."""
    global _sink
    while _originals:
        owner, attr, original = _originals.pop()
        setattr(owner, attr, original)
    _sink = None


def _viztracer_sink():
    try:
        from viztracer import get_tracer
    except ImportError:
        raise RuntimeError("instrument() needs a sink, or viztracer installed "
                           "(pip install viztracer)") from None
    tracer = get_tracer()
    if tracer is None:
        raise RuntimeError("no viztracer tracer is running: start one before "
                           "instrument(), or pass a sink")
    return lambda name, args=None: tracer.log_instant(name, args=args)


# -- reporting helpers ------------------------------------------------------
#
# A thread-local depth counter marks "inside an instrumented call": nested
# calls (the stdlib's own use of Condition, Event, ...) stay unreported.
# It is bumped inline, not via a context manager, so the hot path adds no
# extra frames for profilers to record.

def _emit(name, args=None):
    sink = _sink
    if sink is None:
        return
    _local.depth = getattr(_local, "depth", 0) + 1  # a synchronizing sink
    try:                                            # must not report itself
        sink(name, args)
    except Exception as exc:  # never fail the program for a lost marker
        try:  # (warnings may be configured as errors: swallow those too)
            _warn(f"rvdebugger.instrument sink failed on {name!r}: {exc!r}")
        except Exception:
            pass
    finally:
        _local.depth -= 1


if sys.version_info >= (3, 12):
    def _warn(message):
        # attribute the warning to the program's call, not to this module
        warnings.warn(message, RuntimeWarning, skip_file_prefixes=(__file__,))
else:  # pragma: no cover - best effort: user code is usually 3 frames up
    def _warn(message):
        warnings.warn(message, RuntimeWarning, stacklevel=4)


def _reporting(original, before=None, after=None):
    """Wrap ``original`` so it runs unreported, with marker hooks around it.

    ``before(self, *args, **kwargs)`` runs first and may return state for
    ``after(self, state, result)``. Both are skipped for nested calls and
    for hidden (stdlib-internal) objects.
    """
    def wrapper(self, *args, **kwargs):
        depth = getattr(_local, "depth", 0)
        report = depth == 0 and not getattr(self, _HIDDEN, False)
        state = before(self, *args, **kwargs) if report and before else None
        _local.depth = depth + 1
        try:
            result = original(self, *args, **kwargs)
        finally:
            _local.depth = depth
        if report and after:
            after(self, state, result)
        return result
    return wrapper


# -- queue.Queue: SEND / RECV ----------------------------------------------

def _make_queue_put(original):
    def wrapper(self, item, *args, **kwargs):
        depth = getattr(_local, "depth", 0)
        if depth:
            return original(self, item, *args, **kwargs)
        with _registry_lock:
            state = self.__dict__.get(_QUEUE)
            if state is None:
                state = self.__dict__[_QUEUE] = [itertools.count(1),
                                                 defaultdict(deque)]
            msg_id = next(state[0])
            # Keyed by identity: the item stays referenced by the queue until
            # it is dequeued, so id(item) is stable for exactly that long.
            ids = state[1][id(item)]
            ids.append(msg_id)
        _local.depth = depth + 1
        try:
            result = original(self, item, *args, **kwargs)
        except BaseException:  # queue.Full, or interrupted: nothing was sent
            with _registry_lock:
                if msg_id in ids:
                    ids.remove(msg_id)
            raise
        finally:
            _local.depth = depth
        _emit(f"SEND {name_of(self)}#{msg_id}")
        return result
    return wrapper


def _queue_get_after(q, state, item):
    with _registry_lock:
        in_flight = q.__dict__.get(_QUEUE, (None, {}))[1]
        ids = in_flight.get(id(item))
        msg_id = ids.popleft() if ids else None
        if ids is not None and not ids:
            del in_flight[id(item)]
    if msg_id is not None:  # items put before install() have no send to link
        _emit(f"RECV {name_of(q)}#{msg_id}")


# -- Condition / Event: NOTIFY / WAKE ---------------------------------------

def _notify_before(obj, *args, **kwargs):
    _emit(f"NOTIFY {name_of(obj)}")  # before waking anyone: notify precedes wake


def _wake_after(obj, state, woke):
    if woke:  # False means the wait timed out: nothing caused it
        _emit(f"WAKE {name_of(obj)}")


# -- Thread: SPAWN / JOIN ---------------------------------------------------

def _start_before(thread, *args, **kwargs):
    # The child sets its ``_started`` event on its own thread, outside the
    # parent's unreported start() call: hide it explicitly.
    started = getattr(thread, "_started", None)
    if started is not None:
        setattr(started, _HIDDEN, True)


def _start_after(thread, state, result):
    # After start(): native_id is only known once the thread runs. The
    # replay links to the child's first step even if it was logged earlier.
    _emit(f"SPAWN {thread.name}", {"tid": thread.native_id})


def _join_after(thread, state, result):
    if not thread.is_alive():  # a join that timed out joined nothing
        _emit(f"JOIN {thread.name}", {"tid": thread.native_id})


# -- Barrier: ARRIVE / DEPART -----------------------------------------------
#
# Rounds are tagged inside the barrier's own critical section: Barrier.wait
# calls _enter() under its condition lock, in the same order it counts the
# threads, so a thread's tag is the round it really joins — even with more
# threads than parties, or a fast thread reaching round n+1 before a slow
# one has left round n. The round advances when a round is released, and on
# reset() (the only way to reuse a broken or aborted barrier).
#
# Markers are emitted under the barrier's lock: a sink must not wait on the
# barrier it is reporting.

def _make_barrier_wait(original):
    def wrapper(self, *args, **kwargs):
        depth = getattr(_local, "depth", 0)
        if depth or getattr(self, _HIDDEN, False):
            # nested (e.g. from a barrier action): unreported, and it must
            # not touch the outer wait's tag
            return original(self, *args, **kwargs)
        _local.barrier = self  # ask our _enter hook to tag this wait
        _local.depth = depth + 1
        try:
            result = original(self, *args, **kwargs)
        finally:
            _local.depth = depth
            _local.barrier = None
            tag = _local.__dict__.pop("barrier_tag", None)
        if tag is not None:  # only reached when the round completed
            _emit(f"DEPART {tag}")
        return result
    return wrapper


def _make_barrier_enter(original):
    def wrapper(self):
        original(self)  # returns holding the barrier's lock, round open
        if getattr(_local, "barrier", None) is self:
            _local.barrier = None
            tag = f"{name_of(self)}#{self.__dict__.get(_ROUND, 1)}"
            _local.barrier_tag = tag
            _emit(f"ARRIVE {tag}")
    return wrapper


def _next_round(barrier):
    barrier.__dict__[_ROUND] = barrier.__dict__.get(_ROUND, 1) + 1


def _make_barrier_release(original):
    def wrapper(self):
        original(self)  # the last thread, under the barrier's lock
        _next_round(self)
    return wrapper


def _barrier_reset(self):
    """``Barrier.reset`` (same body, Python 3.9-3.14), advancing the round.

    Re-implemented so the round advances under the barrier's lock, in step
    with the reset itself: waiters it breaks keep their round (left without
    a departure); threads entering after it start a fresh one. An idle
    barrier (no waiters, not broken) keeps its round.
    """
    depth = getattr(_local, "depth", 0)
    _local.depth = depth + 1  # the inner notify_all is not the program's
    try:
        with self._cond:
            if self._count > 0 or self._state != 0:
                _next_round(self)
            if self._count > 0:
                if self._state == 0:
                    self._state = -1  # reset the barrier, waking up threads
                elif self._state == -2:
                    self._state = -1  # broken: reset when the last one exits
            else:
                self._state = 0
            self._cond.notify_all()
    finally:
        _local.depth = depth


def _silent(original):
    return _reporting(original)


_PATCHES = [
    (queue.Queue, "put", _make_queue_put),
    (queue.Queue, "get", lambda o: _reporting(o, after=_queue_get_after)),
    (threading.Condition, "notify", lambda o: _reporting(o, _notify_before)),
    (threading.Condition, "notify_all", lambda o: _reporting(o, _notify_before)),
    (threading.Condition, "wait", lambda o: _reporting(o, after=_wake_after)),
    (threading.Event, "set", lambda o: _reporting(o, _notify_before)),
    (threading.Event, "wait", lambda o: _reporting(o, after=_wake_after)),
    (threading.Thread, "start", lambda o: _reporting(o, _start_before, _start_after)),
    (threading.Thread, "join", lambda o: _reporting(o, after=_join_after)),
    (threading.Barrier, "wait", _make_barrier_wait),
    (threading.Barrier, "_enter", _make_barrier_enter),
    (threading.Barrier, "_release", _make_barrier_release),
    # (a fresh function per install: wraps() writes onto the wrapper)
    (threading.Barrier, "reset", lambda o: lambda self: _barrier_reset(self)),
    (threading.Barrier, "abort", _silent),
    # Semaphores are built on a Condition; report neither side of them.
    # (__enter__ is a class-level alias of the original acquire.)
    (threading.Semaphore, "acquire", _silent),
    (threading.Semaphore, "__enter__", _silent),
    (threading.Semaphore, "release", _silent),
    (threading.BoundedSemaphore, "release", _silent),
    # A profiler hook (viztracer's) calling current_thread() in a thread
    # that is still bootstrapping creates a _DummyThread, whose __init__
    # sets its own internal event.
    (threading._DummyThread, "__init__", _silent),
]
