"""Unit and end-to-end replay tests for automatic lock instrumentation."""

import importlib.util
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _ensure_rerun_stub():
    """Install a lightweight ``rerun`` stub if ``rerun-sdk`` is not installed."""
    if "rerun" in sys.modules:
        return sys.modules["rerun"]
    try:
        import rerun  # noqa: F401
        return sys.modules["rerun"]
    except ImportError:
        pass

    rr = types.ModuleType("rerun")

    class _Payload:
        def __init__(self, kind, **kwargs):
            self.kind = kind
            self.kwargs = kwargs

    class _ViewCoordinates:
        RIGHT_HAND_Y_UP = "RIGHT_HAND_Y_UP"

    class _Clear:
        def __init__(self, recursive=False):
            self.recursive = recursive

    def _make_kind(kind):
        return lambda **kwargs: _Payload(kind, **kwargs)

    rr.Points3D = _make_kind("Points3D")
    rr.LineStrips3D = _make_kind("LineStrips3D")
    rr.Boxes3D = _make_kind("Boxes3D")
    rr.TextDocument = lambda text: _Payload("TextDocument", text=text)
    rr.AnyValues = lambda **kwargs: _Payload("AnyValues", **kwargs)
    rr.ViewCoordinates = _ViewCoordinates
    rr.Clear = _Clear
    rr.init = lambda *args, **kwargs: None
    rr.set_time = lambda timeline, timestamp=None: None
    rr.log = lambda path, entity: None

    sys.modules["rerun"] = rr
    return rr


_ensure_rerun_stub()

import rvdebugger  # noqa: E402
import rvdebugger.debugger  # noqa: E402
import rvdebugger.trace  # noqa: E402
from rvdebugger import style  # noqa: E402
from rvdebugger.instrument import is_instrumented  # noqa: E402
from rvdebugger.vizplugin import get_vizplugin  # noqa: E402


class _FakeTracer:
    """Minimal VizTracer stand-in recording instant and var events."""

    def __init__(self):
        self.instants = []
        self.vars = []
        self.events = []
        self._lock = threading._allocate_lock()

    def _tid(self):
        return threading.get_ident()

    def _ts_us(self):
        import time
        return time.monotonic() * 1e6

    def log_instant(self, name):
        ts = self._ts_us()
        tid = self._tid()
        with self._lock:
            self.instants.append((threading.current_thread().name, name))
            self.events.append({
                "pid": 1,
                "tid": tid,
                "ts": ts,
                "ph": "i",
                "name": name,
                "args": None,
                "s": "t",
            })

    def log_var(self, name, value):
        ts = self._ts_us()
        tid = self._tid()
        with self._lock:
            self.vars.append((threading.current_thread().name, name, value))
            self.events.append({
                "pid": 1,
                "tid": tid,
                "ts": ts,
                "ph": "i",
                "name": name,
                "args": {"object": repr(value)},
                "s": "t",
            })


class TestInstrumentPrimitives(unittest.TestCase):
    def setUp(self):
        rvdebugger.uninstrument()

    def tearDown(self):
        rvdebugger.uninstrument()

    def test_lock_acquire_context_timeout_and_error(self):
        events = []
        tracer = _FakeTracer()
        with rvdebugger.instrument(
            tracer=tracer,
            on_event=lambda verb, name, tname: events.append((verb, name)),
            reset_names=True,
        ):
            self.assertTrue(is_instrumented())
            my_lock = threading.Lock()
            self.assertTrue(my_lock.acquire())
            # Second acquire with short timeout from another thread must emit BLOCKED.
            blocked_res = []

            def contender():
                blocked_res.append(my_lock.acquire(timeout=0.01))

            t = threading.Thread(target=contender, name="worker")
            t.start()
            t.join()
            self.assertEqual(blocked_res, [False])

            my_lock.release()
            with my_lock:
                self.assertTrue(my_lock.locked())

            with self.assertRaises(RuntimeError):
                my_lock.release()

        self.assertFalse(is_instrumented())
        self.assertEqual(
            events,
            [
                ("LOCK", "my_lock"),
                ("BLOCKED", "my_lock"),
                ("RELEASE", "my_lock"),
                ("LOCK", "my_lock"),
                ("RELEASE", "my_lock"),
            ],
        )
        self.assertEqual(
            [e[1] for e in tracer.instants],
            [
                "LOCK my_lock",
                "BLOCKED my_lock",
                "RELEASE my_lock",
                "LOCK my_lock",
                "RELEASE my_lock",
            ],
        )
        self.assertEqual(
            [(v[1], v[2]) for v in tracer.vars],
            [
                ("my_lock.owner", "MainThread"),
                ("my_lock.owner", "-"),
                ("my_lock.owner", "MainThread"),
                ("my_lock.owner", "-"),
            ],
        )

    def test_rlock_reentrancy_and_unowned_release(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            re_lock = threading.RLock()
            re_lock.acquire()
            re_lock.acquire()
            re_lock.release()
            re_lock.release()

            # Unowned release from another thread must raise without corrupting depth.
            err = []

            def bad_release():
                try:
                    re_lock.release()
                except RuntimeError as exc:
                    err.append(exc)

            t = threading.Thread(target=bad_release)
            t.start()
            t.join()
            self.assertEqual(len(err), 1)

            with re_lock:
                pass

        self.assertEqual(
            events,
            [
                ("LOCK", "re_lock"),
                ("RELEASE", "re_lock"),
                ("LOCK", "re_lock"),
                ("RELEASE", "re_lock"),
            ],
        )

    def test_condition_default_explicit_and_wait_timeout(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            cond_default = threading.Condition()
            with cond_default:
                cond_default.notify()
                got = cond_default.wait(timeout=0.01)
                self.assertFalse(got)

            base_lock = threading.Lock()
            cond_explicit = threading.Condition(base_lock)
            with cond_explicit:
                cond_explicit.notify_all()
                got2 = cond_explicit.wait(timeout=0.01)
                self.assertFalse(got2)

        self.assertEqual(
            events,
            [
                ("LOCK", "cond_default"),
                ("RELEASE", "cond_default"),
                ("BLOCKED", "cond_default"),
                ("LOCK", "cond_default"),
                ("RELEASE", "cond_default"),
                ("LOCK", "base_lock"),
                ("RELEASE", "base_lock"),
                ("BLOCKED", "base_lock"),
                ("LOCK", "base_lock"),
                ("RELEASE", "base_lock"),
            ],
        )

    def test_condition_wakeup_between_threads(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n, t)),
            reset_names=True,
        ):
            ready_cond = threading.Condition()
            flag = [False]

            def notifier():
                with ready_cond:
                    flag[0] = True
                    ready_cond.notify()

            with ready_cond:
                t = threading.Thread(target=notifier, name="notifier")
                t.start()
                while not flag[0]:
                    self.assertTrue(ready_cond.wait(timeout=1.0))
            t.join()

        self.assertNotIn("BLOCKED", [e[0] for e in events])
        self.assertEqual(events[0], ("LOCK", "ready_cond", "MainThread"))
        self.assertEqual(events[1], ("RELEASE", "ready_cond", "MainThread"))
        self.assertEqual(events[-1], ("RELEASE", "ready_cond", "MainThread"))

    def test_semaphore_and_bounded_semaphore(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            sem = threading.Semaphore(1)
            with sem:
                self.assertFalse(sem.acquire(timeout=0.01))

            bsem = threading.BoundedSemaphore(1)
            bsem.acquire()
            bsem.release()
            with self.assertRaises(ValueError):
                bsem.release()

        self.assertEqual(
            events,
            [
                ("LOCK", "sem"),
                ("BLOCKED", "sem"),
                ("RELEASE", "sem"),
                ("LOCK", "bsem"),
                ("RELEASE", "bsem"),
            ],
        )

    def test_semaphore_release_zero_emits_nothing(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            sem = threading.Semaphore(1)
            with self.assertRaises(ValueError):
                sem.release(0)
            bsem = threading.BoundedSemaphore(1)
            with self.assertRaises(ValueError):
                bsem.release(0)

        self.assertEqual(events, [])

    def test_nonblocking_acquire_does_not_emit_blocked(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            lk = threading.Lock()
            rlk = threading.RLock()
            sem = threading.Semaphore(1)
            self.assertTrue(lk.acquire())
            self.assertTrue(rlk.acquire())
            self.assertTrue(sem.acquire())

            results = []

            def try_all():
                results.append(lk.acquire(blocking=False))
                results.append(rlk.acquire(blocking=False))
                results.append(sem.acquire(blocking=False))

            t = threading.Thread(target=try_all)
            t.start()
            t.join()
            self.assertEqual(results, [False, False, False])

            lk.release()
            rlk.release()
            sem.release()

        self.assertNotIn("BLOCKED", [e[0] for e in events])

    def test_stdlib_internals_filtered_by_default(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            ev = threading.Event()
            ev.set()
            ev.wait(timeout=0.01)

            q = queue.Queue()
            q.put(1)
            self.assertEqual(q.get(), 1)

            barrier = threading.Barrier(2)

            def waiter():
                barrier.wait(timeout=1.0)

            t = threading.Thread(target=waiter, name="bworker")
            t.start()
            barrier.wait(timeout=1.0)
            t.join()

        self.assertEqual(events, [])

    def test_autonaming_dedup_name_lock_and_wrap_lock(self):
        raw_lock = threading.Lock()
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            wrapped = rvdebugger.wrap_lock(raw_lock, name="pre_existing")
            with wrapped:
                pass

            locks = []
            for _ in range(3):
                l = threading.Lock()
                locks.append(l)
            for item in locks:
                with item:
                    pass

            rvdebugger.name_lock(locks[0], "renamed_lock")
            with locks[0]:
                pass

        self.assertEqual(
            events,
            [
                ("LOCK", "pre_existing"),
                ("RELEASE", "pre_existing"),
                ("LOCK", "l"),
                ("RELEASE", "l"),
                ("LOCK", "l_2"),
                ("RELEASE", "l_2"),
                ("LOCK", "l_3"),
                ("RELEASE", "l_3"),
                ("LOCK", "renamed_lock"),
                ("RELEASE", "renamed_lock"),
            ],
        )

    def test_wrap_lock_all_primitives(self):
        raw_rlock = threading.RLock()
        raw_cond_rlock = threading.Condition()
        raw_cond_plain = threading.Condition(threading.Lock())
        raw_sem = threading.Semaphore(1)
        raw_bsem = threading.BoundedSemaphore(1)

        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            w_rlock = rvdebugger.wrap_lock(raw_rlock, name="w_rlock")
            with w_rlock:
                with w_rlock:
                    pass

            w_cond_rlock = rvdebugger.wrap_lock(raw_cond_rlock, name="w_cond_rlock")
            flag = [False]

            def wakeup():
                with w_cond_rlock:
                    flag[0] = True
                    w_cond_rlock.notify()

            with w_cond_rlock:
                t = threading.Thread(target=wakeup)
                t.start()
                self.assertTrue(w_cond_rlock.wait_for(lambda: flag[0], timeout=1.0))
            t.join()

            w_cond_plain = rvdebugger.wrap_lock(raw_cond_plain, name="w_cond_plain")
            with w_cond_plain:
                w_cond_plain.notify()
                self.assertFalse(w_cond_plain.wait(timeout=0.01))

            w_sem = rvdebugger.wrap_lock(raw_sem, name="w_sem")
            with w_sem:
                pass
            with self.assertRaises(ValueError):
                w_sem.release(0)

            w_bsem = rvdebugger.wrap_lock(raw_bsem, name="w_bsem")
            with w_bsem:
                pass
            with self.assertRaises(ValueError):
                w_bsem.release()

        self.assertEqual(
            events,
            [
                ("LOCK", "w_rlock"),
                ("RELEASE", "w_rlock"),
                ("LOCK", "w_cond_rlock"),
                ("RELEASE", "w_cond_rlock"),
                ("LOCK", "w_cond_rlock"),
                ("RELEASE", "w_cond_rlock"),
                ("LOCK", "w_cond_rlock"),
                ("RELEASE", "w_cond_rlock"),
                ("LOCK", "w_cond_plain"),
                ("RELEASE", "w_cond_plain"),
                ("BLOCKED", "w_cond_plain"),
                ("LOCK", "w_cond_plain"),
                ("RELEASE", "w_cond_plain"),
                ("LOCK", "w_sem"),
                ("RELEASE", "w_sem"),
                ("LOCK", "w_bsem"),
                ("RELEASE", "w_bsem"),
            ],
        )

    def test_condition_name_lock_sync_and_validation(self):
        events = []
        raw_cond = threading.Condition(threading.Lock())
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            cond = threading.Condition()
            rvdebugger.name_lock(cond, "synced_cond")
            with cond:
                self.assertFalse(cond.wait(timeout=0.01))

            base = threading.Lock()
            cond2 = threading.Condition(base)
            rvdebugger.name_lock(base, "renamed_base")
            with cond2:
                self.assertFalse(cond2.wait(timeout=0.01))

            wrapped_cond = rvdebugger.wrap_lock(raw_cond, name="wrapped_cond")
            rvdebugger.name_lock(wrapped_cond, "wrapped_renamed")
            with wrapped_cond:
                self.assertFalse(wrapped_cond.wait(timeout=0.01))

            for bad in ("", "   ", None):
                with self.assertRaises(ValueError):
                    rvdebugger.name_lock(cond, bad)
            for bad in ("", "   "):
                with self.assertRaises(ValueError):
                    rvdebugger.wrap_lock(threading._allocate_lock(), name=bad)

        self.assertEqual(
            events,
            [
                ("LOCK", "synced_cond"),
                ("RELEASE", "synced_cond"),
                ("BLOCKED", "synced_cond"),
                ("LOCK", "synced_cond"),
                ("RELEASE", "synced_cond"),
                ("LOCK", "renamed_base"),
                ("RELEASE", "renamed_base"),
                ("BLOCKED", "renamed_base"),
                ("LOCK", "renamed_base"),
                ("RELEASE", "renamed_base"),
                ("LOCK", "wrapped_renamed"),
                ("RELEASE", "wrapped_renamed"),
                ("BLOCKED", "wrapped_renamed"),
                ("LOCK", "wrapped_renamed"),
                ("RELEASE", "wrapped_renamed"),
            ],
        )

    def test_repeated_instrument_preserves_unique_names(self):
        events = []
        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
            reset_names=True,
        ):
            l = threading.Lock()
            with l:
                pass

        with rvdebugger.instrument(
            on_event=lambda v, n, t: events.append((v, n)),
        ):
            l = threading.Lock()
            with l:
                pass

        self.assertEqual(
            events,
            [
                ("LOCK", "l"),
                ("RELEASE", "l"),
                ("LOCK", "l_2"),
                ("RELEASE", "l_2"),
            ],
        )

    def test_concise_repr(self):
        with rvdebugger.instrument(reset_names=True):
            lk = threading.Lock()
            rlk = threading.RLock()
            cond = threading.Condition()
            sem = threading.Semaphore(2)
            bsem = threading.BoundedSemaphore(1)

            self.assertEqual(repr(lk), "<Lock 'lk' (unlocked)>")
            with lk:
                self.assertEqual(repr(lk), "<Lock 'lk' (locked)>")
            self.assertEqual(repr(rlk), "<RLock 'rlk' (depth=0)>")
            with rlk:
                self.assertEqual(repr(rlk), "<RLock 'rlk' (depth=1)>")
            self.assertEqual(repr(cond), "<Condition 'cond'>")
            self.assertEqual(repr(sem), "<Semaphore 'sem' (value=2)>")
            self.assertEqual(repr(bsem), "<BoundedSemaphore 'bsem' (value=1)>")

    def test_import_instrument_and_vizplugin_without_rerun(self):
        script = (
            "import sys\n"
            "class _BlockRerun:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'rerun' or fullname.startswith('rerun.'):\n"
            "            raise ModuleNotFoundError('No module named rerun')\n"
            "sys.meta_path.insert(0, _BlockRerun())\n"
            "import rvdebugger\n"
            "import rvdebugger.instrument\n"
            "import rvdebugger.vizplugin\n"
            "plugin = rvdebugger.vizplugin.get_vizplugin('')\n"
            "assert plugin.support_version() == '0.15.0'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_vizplugin_lifecycle(self):
        plugin = get_vizplugin("")
        self.assertEqual(plugin.support_version(), "0.15.0")
        self.assertEqual(plugin.message("event", {"when": "initialize"}), {})
        self.assertTrue(is_instrumented())
        self.assertEqual(plugin.message("event", {"when": "post-stop"}), {})
        self.assertFalse(is_instrumented())
        self.assertEqual(plugin.message("event", {"when": "pre-start"}), {})
        self.assertTrue(is_instrumented())
        ret = plugin.message("command", {"cmd_type": "terminate"})
        self.assertEqual(ret, {"success": True})
        self.assertFalse(is_instrumented())

    @unittest.skipUnless(
        importlib.util.find_spec("viztracer") is not None,
        "viztracer not installed",
    )
    def test_vizplugin_cli_end_to_end(self):
        workload = (
            "import threading\n"
            "m1 = threading.Lock()\n"
            "def contender():\n"
            "    m1.acquire(timeout=0.015)\n"
            "with m1:\n"
            "    t = threading.Thread(target=contender, name='contender')\n"
            "    t.start()\n"
            "    t.join()\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as sf:
            sf.write(workload)
            script_path = sf.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            out_path = tf.name

        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else REPO_ROOT
        )
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "viztracer",
                    "--plugins",
                    "rvdebugger.vizplugin",
                    "--ignore_c_function",
                    "--log_func_args",
                    "-o",
                    out_path,
                    script_path,
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
            self.assertTrue(os.path.exists(out_path))
            with open(out_path) as f:
                raw_events = json.load(f)["traceEvents"]
            instants = [e["name"] for e in raw_events if e.get("ph") == "i"]
            self.assertIn("LOCK m1", instants)
            self.assertIn("BLOCKED m1", instants)
            self.assertIn("RELEASE m1", instants)
        finally:
            for p in (script_path, out_path):
                if os.path.exists(p):
                    os.unlink(p)


class TestStyleAndEndToEndReplay(unittest.TestCase):
    def setUp(self):
        rvdebugger.uninstrument()

    def tearDown(self):
        rvdebugger.uninstrument()

    def _run_replayed_trace(self, trace_path, *, min_duration=0.0):
        logged = []
        with (
            mock.patch.object(
                rvdebugger.trace.rr,
                "Points3D",
                side_effect=lambda **kw: ("Points3D", kw),
            ),
            mock.patch.object(
                rvdebugger.trace.rr,
                "log",
                side_effect=lambda path, entity: logged.append((path, entity)),
            ),
            mock.patch.object(rvdebugger.trace.rr, "set_time"),
        ):
            events = rvdebugger.load_chrome_trace(trace_path)
            dbg = rvdebugger.VisualDebugger(step_delay=0)
            drawn = rvdebugger.replay_trace(dbg, events, min_duration=min_duration)
        return dbg, drawn, logged

    def test_style_fallbacks_preserve_known_and_vary_unknown(self):
        self.assertEqual(style.mutex_height("mutex1"), 2.0)
        self.assertEqual(style.mutex_color("mutex2"), [0, 255, 255])
        self.assertEqual(style.pin_color("mutex1", True), [255, 0, 0])

        h1 = style.mutex_height("results_lock")
        c1 = style.mutex_color("results_lock")
        p1 = style.pin_color("results_lock", False)
        self.assertEqual(h1, style.mutex_height("results_lock"))
        self.assertEqual(c1, style.mutex_color("results_lock"))
        self.assertEqual(len(c1), 3)
        self.assertEqual(len(p1), 3)

        distinct_colors = {
            tuple(style.mutex_color(name))
            for name in ("results_lock", "db_lock", "cache_lock", "queue_lock", "alpha", "beta")
        }
        self.assertGreater(len(distinct_colors), 1)

    def test_end_to_end_auto_instrumented_deadlock_replay(self):
        tracer = _FakeTracer()
        inst_file = os.path.join(REPO_ROOT, "rvdebugger", "instrument.py")

        with rvdebugger.instrument(tracer=tracer, reset_names=True):
            mutex1 = threading.Lock()
            mutex2 = threading.Lock()
            ready = threading.Barrier(2)

            def timed_acquire(lock, timeout=None):
                tid = threading.get_ident()
                start_us = tracer._ts_us()
                ok = lock.acquire() if timeout is None else lock.acquire(timeout=timeout)
                end_us = tracer._ts_us()
                with tracer._lock:
                    instant_ts = next(
                        ev["ts"]
                        for ev in reversed(tracer.events)
                        if ev["ph"] == "i" and ev["tid"] == tid and ev["args"] is None
                    )
                    tracer.events.append({
                        "pid": 1,
                        "tid": tid,
                        "ts": start_us,
                        "dur": max(1.0, end_us - start_us),
                        "ph": "X",
                        "name": f"_InstrumentedLock.acquire ({inst_file}:172)",
                    })
                    tracer.events.append({
                        "pid": 1,
                        "tid": tid,
                        "ts": instant_ts - 10.0,
                        "dur": 20.0,
                        "ph": "X",
                        "name": f"_emit ({inst_file}:78)",
                    })
                return ok

            def run_task(first, second):
                tid = threading.get_ident()
                fn_start = tracer._ts_us()
                with tracer._lock:
                    tracer.events.append({
                        "pid": 1,
                        "tid": tid,
                        "ph": "M",
                        "name": "thread_name",
                        "args": {"name": threading.current_thread().name},
                    })
                # Clean acquire/release
                timed_acquire(first)
                first.release()
                # Deadlock cycle
                timed_acquire(first)
                ready.wait()
                got = timed_acquire(second, timeout=0.02)
                ready.wait()
                if got:
                    second.release()
                first.release()
                fn_end = tracer._ts_us()
                with tracer._lock:
                    tracer.events.append({
                        "pid": 1,
                        "tid": tid,
                        "ts": fn_start,
                        "dur": fn_end - fn_start,
                        "ph": "X",
                        "name": "deadlock_phase (/app/demo.py:10)",
                    })

            t1 = threading.Thread(target=run_task, args=(mutex1, mutex2), name="task_a")
            t2 = threading.Thread(target=run_task, args=(mutex2, mutex1), name="task_b")
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({"traceEvents": tracer.events}, tf)
            trace_path = tf.name

        try:
            dbg, drawn, logged = self._run_replayed_trace(trace_path)
        finally:
            os.unlink(trace_path)

        # Wrapper frames must not appear as steps in the debugger.
        names = [s.function_name for s in dbg.steps]
        self.assertNotIn("_InstrumentedLock.acquire", names)
        self.assertNotIn("_emit", names)
        self.assertGreater(drawn, 0)

        blocked_steps = [s for s in dbg.steps if s.function_name.startswith("blocked")]
        self.assertEqual(len(blocked_steps), 2)
        for bstep in blocked_steps:
            self.assertEqual(bstep.depth, 1)
            self.assertIsNotNone(bstep.duration)
            self.assertGreater(bstep.duration, 0.005)

        deadlock_logs = [
            (path, payload)
            for path, payload in logged
            if path.startswith("deadlock_")
            and isinstance(payload, tuple)
            and payload[0] == "Points3D"
        ]
        self.assertGreaterEqual(len(deadlock_logs), 1)
        self.assertEqual(deadlock_logs[0][1][1]["labels"], ["DEADLOCK DETECTED"])

    def test_existing_demo_lock_trace_still_replays(self):
        sample = os.path.join(REPO_ROOT, "examples", "demo_lock_trace.json")
        _, drawn, logged = self._run_replayed_trace(sample, min_duration=0.001)
        self.assertGreater(drawn, 0)
        deadlock_logs = [
            (path, payload)
            for path, payload in logged
            if path.startswith("deadlock_")
            and isinstance(payload, tuple)
            and payload[0] == "Points3D"
        ]
        self.assertGreaterEqual(len(deadlock_logs), 1)
        self.assertEqual(deadlock_logs[0][1][1]["labels"], ["DEADLOCK DETECTED"])


if __name__ == "__main__":
    unittest.main()
