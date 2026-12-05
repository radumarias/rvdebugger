"""Automatic lock instrumentation for Python ``threading`` primitives.

Monkeypatches :func:`threading.Lock`, :func:`threading.RLock`,
:class:`threading.Condition`, :class:`threading.Semaphore`, and
:class:`threading.BoundedSemaphore` so lock operations automatically emit the
``LOCK <name>`` / ``RELEASE <name>`` / ``BLOCKED <name>`` instant-event markers
understood by :func:`rvdebugger.trace.replay_trace`.
"""

import linecache
import os
import re
import sys
import threading
import time

_ORIG_LOCK = threading.Lock
_ORIG_RLOCK = threading.RLock
_ORIG_CONDITION = threading.Condition
_ORIG_SEMAPHORE = threading.Semaphore
_ORIG_BOUNDED_SEMAPHORE = threading.BoundedSemaphore
_RAW_LOCK_FACTORY = threading._allocate_lock

_RVDEBUGGER_DIR = os.path.realpath(os.path.dirname(__file__))
_STDLIB_DIR = os.path.realpath(os.path.dirname(threading.__file__))
_SKIP_VENDOR_SEGMENTS = (
    f"{os.sep}viztracer{os.sep}",
    f"{os.sep}rerun{os.sep}",
)
_SITE_SEGMENTS = (
    f"{os.sep}site-packages{os.sep}",
    f"{os.sep}dist-packages{os.sep}",
)
_ASSIGN_RE = re.compile(
    r"^\s*(?:self\.)?([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*"
    r"(?:[\w.]+\.)?(?:Lock|RLock|Condition|Semaphore|BoundedSemaphore)\b"
)

_tls = threading.local()
_registry_lock = _RAW_LOCK_FACTORY()
_used_names = set()
_type_counters = {}
_active = False
_config = {
    "tracer": None,
    "on_event": None,
    "log_owner": True,
    "include_stdlib": False,
}


class _suppressed:
    """Thread-local guard preventing recursive or nested instrumentation."""

    def __enter__(self):
        _tls.depth = getattr(_tls, "depth", 0) + 1
        return self

    def __exit__(self, *args):
        _tls.depth = max(0, getattr(_tls, "depth", 1) - 1)


def _is_suppressed():
    return getattr(_tls, "depth", 0) > 0


def _resolve_tracer():
    tracer = _config["tracer"]
    if tracer is not None:
        return tracer
    try:
        import viztracer
    except ImportError:
        return None
    return viztracer.get_tracer()


def _emit(verb, lock_name):
    """Emit a lock marker to the configured VizTracer instance and/or callback."""
    with _suppressed():
        thread_name = threading.current_thread().name
        tracer = _resolve_tracer()
        if tracer is not None:
            tracer.log_instant(f"{verb} {lock_name}")
            if _config["log_owner"] and hasattr(tracer, "log_var"):
                if verb == "LOCK":
                    tracer.log_var(f"{lock_name}.owner", thread_name)
                elif verb == "RELEASE":
                    tracer.log_var(f"{lock_name}.owner", "-")
        on_event = _config["on_event"]
        if on_event is not None:
            on_event(verb, lock_name, thread_name)


def _should_instrument_caller(frame, include_stdlib):
    """Return True if the call site ``frame`` should be auto-instrumented."""
    if _is_suppressed() or frame is None:
        return False
    filename = frame.f_code.co_filename
    if not filename:
        return False
    if filename.startswith("<frozen"):
        return False
    real = os.path.realpath(filename)
    if real == _RVDEBUGGER_DIR or real.startswith(_RVDEBUGGER_DIR + os.sep):
        return False
    if any(seg in real for seg in _SKIP_VENDOR_SEGMENTS):
        return False
    if not include_stdlib:
        is_site = any(seg in real for seg in _SITE_SEGMENTS)
        if not is_site and (real == _STDLIB_DIR or real.startswith(_STDLIB_DIR + os.sep)):
            return False
    return True


def _infer_base_name(frame, fallback_prefix):
    """Extract variable name from the caller assignment line, if possible."""
    if frame is not None:
        line = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
        match = _ASSIGN_RE.match(line)
        if match:
            return match.group(1), False
    return fallback_prefix, True


def _allocate_name(preferred=None, *, frame=None, fallback_prefix="lock"):
    """Return a unique lock name, deduplicating collisions across locks."""
    if preferred:
        base, numbered = preferred, False
    else:
        base, numbered = _infer_base_name(frame, fallback_prefix)

    with _registry_lock:
        if numbered:
            idx = _type_counters.get(base, 0) + 1
            candidate = f"{base}_{idx}"
            while candidate in _used_names:
                idx += 1
                candidate = f"{base}_{idx}"
            _type_counters[base] = idx
            _used_names.add(candidate)
            return candidate

        if base not in _used_names:
            _used_names.add(base)
            return base

        idx = _type_counters.get(base, 1) + 1
        candidate = f"{base}_{idx}"
        while candidate in _used_names:
            idx += 1
            candidate = f"{base}_{idx}"
        _type_counters[base] = idx
        _used_names.add(candidate)
        return candidate


def _caller_frame(depth=2):
    try:
        return sys._getframe(depth)
    except ValueError:
        return None


class _InstrumentedLock:
    """Wrapper around a raw ``_thread.lock`` emitting LOCK/RELEASE/BLOCKED."""

    def __init__(self, lock, name):
        self._lock = lock
        self._rv_name = name

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if not _is_suppressed():
            if ok:
                _emit("LOCK", self._rv_name)
            elif blocking:
                _emit("BLOCKED", self._rv_name)
        return ok

    def release(self):
        self._lock.release()
        if not _is_suppressed():
            _emit("RELEASE", self._rv_name)

    def locked(self):
        return self._lock.locked()

    def _at_fork_reinit(self):
        if hasattr(self._lock, "_at_fork_reinit"):
            self._lock._at_fork_reinit()

    def __enter__(self):
        self.acquire()
        return True

    def __exit__(self, *args):
        self.release()

    def __repr__(self):
        status = "locked" if self._lock.locked() else "unlocked"
        return f"<Lock {self._rv_name!r} ({status})>"


class _InstrumentedRLock:
    """Wrapper around a raw ``RLock`` emitting events only on outermost acquire/release."""

    def __init__(self, lock, name):
        self._lock = lock
        self._rv_name = name
        self._depth = 0

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self._depth += 1
            if self._depth == 1 and not _is_suppressed():
                _emit("LOCK", self._rv_name)
        elif blocking and not _is_suppressed():
            _emit("BLOCKED", self._rv_name)
        return ok

    def release(self):
        if not self._lock._is_owned():
            self._lock.release()
            return
        self._depth = max(0, self._depth - 1)
        emit_release = self._depth == 0
        self._lock.release()
        if emit_release and not _is_suppressed():
            _emit("RELEASE", self._rv_name)

    def _release_save(self):
        saved_depth = self._depth
        self._depth = 0
        saved = self._lock._release_save()
        if not _is_suppressed():
            _emit("RELEASE", self._rv_name)
        return saved, saved_depth

    def _acquire_restore(self, state):
        saved, saved_depth = state
        self._lock._acquire_restore(saved)
        self._depth = saved_depth
        if not _is_suppressed():
            _emit("LOCK", self._rv_name)

    def _is_owned(self):
        return self._lock._is_owned()

    def _at_fork_reinit(self):
        self._depth = 0
        if hasattr(self._lock, "_at_fork_reinit"):
            self._lock._at_fork_reinit()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()

    def __repr__(self):
        return f"<RLock {self._rv_name!r} (depth={self._depth})>"


def _condition_wait(cond, super_wait, timeout=None):
    """Shared ``wait`` instrumentation for Condition subclasses and wrappers."""
    if not cond._is_owned():
        raise RuntimeError("cannot wait on un-acquired lock")
    emit = not _is_suppressed()
    if emit:
        _emit("RELEASE", cond._rv_name)
    try:
        with _suppressed():
            gotit = super_wait(timeout)
    except BaseException:
        if emit:
            _emit("LOCK", cond._rv_name)
        raise
    if emit:
        if not gotit:
            _emit("BLOCKED", cond._rv_name)
        _emit("LOCK", cond._rv_name)
    return gotit


class _InstrumentedCondition(_ORIG_CONDITION):
    """``threading.Condition`` subclass that avoids internal/probe marker noise."""

    def __init__(self, lock=None, *, _rv_name=None):
        if lock is None:
            with _suppressed():
                raw = _ORIG_RLOCK()
            wrapped = _InstrumentedRLock(
                raw, _rv_name or _allocate_name(fallback_prefix="cond")
            )
        elif hasattr(lock, "_rv_name"):
            wrapped = lock
        else:
            wrapped = wrap_lock(lock, name=_rv_name)
        with _suppressed():
            super().__init__(wrapped)

    @property
    def _rv_name(self):
        return self._lock._rv_name

    @_rv_name.setter
    def _rv_name(self, value):
        self._lock._rv_name = value

    def _is_owned(self):
        with _suppressed():
            return super()._is_owned()

    def wait(self, timeout=None):
        return _condition_wait(self, super().wait, timeout)

    def __repr__(self):
        return f"<Condition {self._rv_name!r}>"


class _WrappedCondition:
    """Proxy wrapping a pre-existing ``threading.Condition`` instance."""

    def __init__(self, cond, name=None):
        self._cond = cond
        if not hasattr(cond._lock, "_rv_name"):
            resolved = name or _allocate_name(fallback_prefix="cond")
            wrapped = wrap_lock(cond._lock, name=resolved)
            cond._lock = wrapped
            cond.acquire = wrapped.acquire
            cond.release = wrapped.release
            if hasattr(wrapped, "_release_save"):
                cond._release_save = wrapped._release_save
            if hasattr(wrapped, "_acquire_restore"):
                cond._acquire_restore = wrapped._acquire_restore
            if hasattr(wrapped, "_is_owned"):
                cond._is_owned = wrapped._is_owned
        elif name is not None:
            name_lock(cond._lock, name)

    @property
    def _rv_name(self):
        return self._cond._lock._rv_name

    @_rv_name.setter
    def _rv_name(self, value):
        self._cond._lock._rv_name = value

    def _is_owned(self):
        with _suppressed():
            return self._cond._is_owned()

    def wait(self, timeout=None):
        return _condition_wait(self, self._cond.wait, timeout)

    def notify(self, n=1):
        with _suppressed():
            return self._cond.notify(n)

    def notify_all(self):
        with _suppressed():
            return self._cond.notify_all()

    def wait_for(self, predicate, timeout=None):
        # Re-implement loop using our wait() so wait() emits RELEASE/LOCK/BLOCKED.
        endtime = None
        waittime = timeout
        result = predicate()
        while not result:
            if waittime is not None:
                if endtime is None:
                    endtime = time.monotonic() + waittime
                else:
                    waittime = endtime - time.monotonic()
                    if waittime <= 0:
                        break
            self.wait(waittime)
            result = predicate()
        return result

    def __enter__(self):
        return self._cond.__enter__()

    def __exit__(self, *args):
        return self._cond.__exit__(*args)

    def __getattr__(self, attr):
        return getattr(self._cond, attr)

    def __repr__(self):
        return f"<Condition {self._rv_name!r}>"


class _SemaphoreMixin:
    """Shared acquire/release/context-manager instrumentation for semaphores."""

    def _instrumented_acquire(self, super_acquire, blocking=True, timeout=None):
        with _suppressed():
            ok = super_acquire(blocking, timeout)
        if not _is_suppressed():
            if ok:
                _emit("LOCK", self._rv_name)
            elif blocking:
                _emit("BLOCKED", self._rv_name)
        return ok

    def _instrumented_release(self, super_release, n=1):
        with _suppressed():
            super_release(n)
        if n > 0 and not _is_suppressed():
            _emit("RELEASE", self._rv_name)

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()


class _InstrumentedSemaphore(_SemaphoreMixin, _ORIG_SEMAPHORE):
    """``threading.Semaphore`` subclass emitting LOCK/RELEASE/BLOCKED markers."""

    def __init__(self, value=1, *, _rv_name=None):
        self._rv_name = _rv_name or _allocate_name(fallback_prefix="sem")
        with _suppressed():
            super().__init__(value)

    def acquire(self, blocking=True, timeout=None):
        return self._instrumented_acquire(super().acquire, blocking, timeout)

    def release(self, n=1):
        self._instrumented_release(super().release, n)

    def __repr__(self):
        return f"<Semaphore {self._rv_name!r} (value={self._value})>"


class _InstrumentedBoundedSemaphore(_SemaphoreMixin, _ORIG_BOUNDED_SEMAPHORE):
    """``threading.BoundedSemaphore`` subclass emitting LOCK/RELEASE/BLOCKED markers."""

    def __init__(self, value=1, *, _rv_name=None):
        self._rv_name = _rv_name or _allocate_name(fallback_prefix="bsem")
        with _suppressed():
            super().__init__(value)

    def acquire(self, blocking=True, timeout=None):
        return self._instrumented_acquire(super().acquire, blocking, timeout)

    def release(self, n=1):
        self._instrumented_release(super().release, n)

    def __repr__(self):
        return f"<BoundedSemaphore {self._rv_name!r} (value={self._value})>"


class _WrappedSemaphore(_SemaphoreMixin):
    """Proxy wrapping a pre-existing ``Semaphore`` or ``BoundedSemaphore``."""

    def __init__(self, sem, name):
        self._sem = sem
        self._rv_name = name

    def acquire(self, blocking=True, timeout=None):
        return self._instrumented_acquire(self._sem.acquire, blocking, timeout)

    def release(self, n=1):
        self._instrumented_release(self._sem.release, n)

    def __getattr__(self, attr):
        return getattr(self._sem, attr)

    def __repr__(self):
        return f"<{type(self._sem).__name__} {self._rv_name!r}>"


def _patched_lock():
    raw = _ORIG_LOCK()
    frame = _caller_frame()
    if not _should_instrument_caller(frame, _config["include_stdlib"]):
        return raw
    return _InstrumentedLock(raw, _allocate_name(frame=frame, fallback_prefix="lock"))


def _patched_rlock():
    raw = _ORIG_RLOCK()
    frame = _caller_frame()
    if not _should_instrument_caller(frame, _config["include_stdlib"]):
        return raw
    return _InstrumentedRLock(raw, _allocate_name(frame=frame, fallback_prefix="rlock"))


def _patched_condition(lock=None):
    frame = _caller_frame()
    if not _should_instrument_caller(frame, _config["include_stdlib"]):
        with _suppressed():
            return _ORIG_CONDITION(lock)
    name = (
        lock._rv_name
        if lock is not None and hasattr(lock, "_rv_name")
        else _allocate_name(frame=frame, fallback_prefix="cond")
    )
    return _InstrumentedCondition(lock, _rv_name=name)


def _patched_semaphore(value=1):
    frame = _caller_frame()
    if not _should_instrument_caller(frame, _config["include_stdlib"]):
        with _suppressed():
            return _ORIG_SEMAPHORE(value)
    return _InstrumentedSemaphore(
        value, _rv_name=_allocate_name(frame=frame, fallback_prefix="sem")
    )


def _patched_bounded_semaphore(value=1):
    frame = _caller_frame()
    if not _should_instrument_caller(frame, _config["include_stdlib"]):
        with _suppressed():
            return _ORIG_BOUNDED_SEMAPHORE(value)
    return _InstrumentedBoundedSemaphore(
        value, _rv_name=_allocate_name(frame=frame, fallback_prefix="bsem")
    )


class _InstrumentHandle:
    """Context manager returned by :func:`instrument`."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        uninstrument()


def instrument(*, tracer=None, on_event=None, log_owner=True,
               include_stdlib=False, reset_names=False):
    """Monkeypatch ``threading`` lock primitives to emit trace markers.

    Emits ``LOCK <name>``, ``RELEASE <name>``, and ``BLOCKED <name>`` instant
    events to ``tracer`` (or the active VizTracer instance if omitted) and/or
    ``on_event(verb, lock_name, thread_name)``. Returns a context manager that
    calls :func:`uninstrument` on exit. Pass ``reset_names=True`` to clear the
    recorded lock-name registry.
    """
    global _active
    with _registry_lock:
        if reset_names:
            _used_names.clear()
            _type_counters.clear()
        _config["tracer"] = tracer
        _config["on_event"] = on_event
        _config["log_owner"] = log_owner
        _config["include_stdlib"] = include_stdlib

        threading.Lock = _patched_lock
        threading.RLock = _patched_rlock
        threading.Condition = _patched_condition
        threading.Semaphore = _patched_semaphore
        threading.BoundedSemaphore = _patched_bounded_semaphore
        _active = True
    return _InstrumentHandle()


def uninstrument():
    """Restore the original ``threading`` lock primitives (idempotent)."""
    global _active
    with _registry_lock:
        threading.Lock = _ORIG_LOCK
        threading.RLock = _ORIG_RLOCK
        threading.Condition = _ORIG_CONDITION
        threading.Semaphore = _ORIG_SEMAPHORE
        threading.BoundedSemaphore = _ORIG_BOUNDED_SEMAPHORE
        _active = False
        _config["tracer"] = None
        _config["on_event"] = None


def is_instrumented():
    """Return True if ``threading`` lock primitives are currently patched."""
    return _active


def _validate_name(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("lock name must be a non-empty string")
    return name.strip()


def name_lock(lock, name):
    """Assign a custom trace display ``name`` to an instrumented ``lock``."""
    clean = _validate_name(name)
    if hasattr(lock, "_rv_name"):
        with _registry_lock:
            _used_names.add(clean)
        lock._rv_name = clean
    return lock


def wrap_lock(lock, name=None):
    """Wrap an already-created ``threading`` primitive for lock tracing."""
    clean = _validate_name(name) if name is not None else None
    if clean is not None:
        with _registry_lock:
            _used_names.add(clean)

    if hasattr(lock, "_rv_name"):
        return name_lock(lock, clean) if clean is not None else lock

    if isinstance(lock, _ORIG_CONDITION):
        return _WrappedCondition(lock, clean)
    if isinstance(lock, _ORIG_BOUNDED_SEMAPHORE):
        resolved = clean or _allocate_name(fallback_prefix="bsem")
        return _WrappedSemaphore(lock, resolved)
    if isinstance(lock, _ORIG_SEMAPHORE):
        resolved = clean or _allocate_name(fallback_prefix="sem")
        return _WrappedSemaphore(lock, resolved)
    if hasattr(lock, "_is_owned") and hasattr(lock, "_release_save"):
        resolved = clean or _allocate_name(fallback_prefix="rlock")
        return _InstrumentedRLock(lock, resolved)
    resolved = clean or _allocate_name(fallback_prefix="lock")
    return _InstrumentedLock(lock, resolved)
