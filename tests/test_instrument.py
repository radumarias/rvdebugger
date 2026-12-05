"""Tests for rvdebugger.instrument (automatic happens-before markers)."""

import os
import queue
import sys
import threading
import time
import warnings
from collections import Counter

import pytest

# Make the repo-root ``rvdebugger`` package importable without installing.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rvdebugger import replay_trace  # noqa: E402
from rvdebugger.instrument import (  # noqa: E402
    install, instrument, label, name_of, uninstall)
from test_trace import StubDebugger  # noqa: E402


class Recorder:
    """A sink collecting (thread name, marker, args) tuples, thread-safely."""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()  # instrumented code must not report it

    def __call__(self, name, args=None):
        with self._lock:
            self.calls.append((threading.current_thread().name, name, args,
                               time.perf_counter()))

    @property
    def markers(self):
        return [name for _, name, _, _ in self.calls]


@pytest.fixture
def rec():
    recorder = Recorder()
    with instrument(recorder):
        yield recorder


def test_queue_send_recv_carry_matching_ids(rec):
    q = label(queue.Queue(), "jobs")
    q.put("a")
    q.put("b")
    assert q.get() == "a"
    assert q.get() == "b"
    # the Queue's internal Condition stays silent
    assert rec.markers == ["SEND jobs#1", "SEND jobs#2", "RECV jobs#1", "RECV jobs#2"]


def test_lifo_queue_receives_link_to_their_own_sends(rec):
    q = label(queue.LifoQueue(), "stack")
    q.put("a")
    q.put("b")
    q.get()
    q.get()
    assert rec.markers == ["SEND stack#1", "SEND stack#2",
                           "RECV stack#2", "RECV stack#1"]


def test_priority_queue_receives_link_to_their_own_sends(rec):
    q = label(queue.PriorityQueue(), "pq")
    q.put((3, "low"))
    q.put((1, "high"))
    assert q.get() == (1, "high")
    assert rec.markers[-1] == "RECV pq#2"


def test_failed_put_sends_nothing(rec):
    q = label(queue.Queue(maxsize=1), "tiny")
    q.put("a")
    with pytest.raises(queue.Full):
        q.put_nowait("b")
    q.get()
    assert rec.markers == ["SEND tiny#1", "RECV tiny#1"]


def test_item_queued_before_install_has_no_recv():
    q = queue.Queue()
    q.put("early")
    recorder = Recorder()
    with instrument(recorder):
        q.get()
    assert recorder.markers == []


def test_condition_notify_and_wake(rec):
    cv = label(threading.Condition(), "cv")
    ready = []

    def waiter():
        with cv:
            cv.wait_for(lambda: ready)

    t = threading.Thread(target=waiter, name="waiter")
    t.start()
    time.sleep(0.05)
    with cv:
        ready.append(True)
        cv.notify_all()
    t.join()
    markers = rec.markers
    assert markers.index("NOTIFY cv") < markers.index("WAKE cv")
    assert ("waiter", "WAKE cv") in [(th, m) for th, m, _, _ in rec.calls]


def test_timed_out_wait_is_not_a_wake(rec):
    cv = label(threading.Condition(), "cv")
    with cv:
        assert cv.wait(timeout=0.01) is False
    assert rec.markers == []


def test_event_set_and_wait(rec):
    ev = label(threading.Event(), "go")
    t = threading.Thread(target=ev.wait, name="waiter")
    t.start()
    time.sleep(0.02)
    ev.set()
    t.join()
    assert [m for m in rec.markers if "go" in m] == ["NOTIFY go", "WAKE go"]


def test_spawn_and_join_carry_the_child_tid(rec):
    t = threading.Thread(target=lambda: None, name="child")
    t.start()
    t.join()
    assert rec.calls[0][1:3] == ("SPAWN child", {"tid": t.native_id})
    assert rec.calls[1][1:3] == ("JOIN child", {"tid": t.native_id})
    assert len(rec.calls) == 2  # Thread internals (its _started event) are silent


def test_join_timeout_is_not_a_join(rec):
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, name="sleeper")
    t.start()
    t.join(timeout=0.01)
    assert "JOIN sleeper" not in rec.markers
    stop.set()
    t.join()
    assert rec.markers[-1] == "JOIN sleeper"


def test_barrier_arrive_and_depart(rec):
    b = label(threading.Barrier(2), "gate")
    t = threading.Thread(target=b.wait, name="other")
    t.start()
    b.wait()
    t.join()
    counts = Counter(m for m in rec.markers if "gate" in m)
    assert counts == {"ARRIVE gate#1": 2, "DEPART gate#1": 2}


def test_semaphore_is_silent(rec):
    sem = threading.Semaphore(1)
    with sem:
        pass
    sem.acquire()
    sem.release()
    assert rec.markers == []


def test_auto_names_count_per_kind():
    q1, q2, cv = queue.Queue(), queue.Queue(), threading.Condition()
    n1, n2 = name_of(q1), name_of(q2)
    assert n1.startswith("queue-") and n2.startswith("queue-") and n1 != n2
    assert name_of(q1) == n1  # stable
    assert name_of(cv).startswith("condition-")


def test_uninstall_restores_the_stdlib():
    original = queue.Queue.put
    install(Recorder())
    try:
        assert queue.Queue.put is not original
        with pytest.raises(RuntimeError):
            install(Recorder())
    finally:
        uninstall()
    assert queue.Queue.put is original


def test_instrumented_markers_replay_as_edges():
    """End to end: recorded markers become the expected arrows."""
    recorder = Recorder()
    jobs = label(queue.Queue(), "jobs")

    def consumer():
        while jobs.get() is not None:
            pass

    with instrument(recorder):
        workers = [threading.Thread(target=consumer, name=f"c{i}") for i in range(2)]
        for w in workers:
            w.start()
        for i in range(4):
            jobs.put(i)
        for _ in workers:
            jobs.put(None)
        for w in workers:
            w.join()

    tids = {"MainThread": 1, "c0": 2, "c1": 3}
    native = {w.native_id: tids[w.name] for w in workers}
    events = [{"thread": thread, "tid": tids[thread], "name": name,
               "ts": ts, "dur": 0.0, "depth": 0, "vars": None, "counter": False,
               "ref_tid": native[args["tid"]] if args else None}
              for thread, name, args, ts in recorder.calls]
    debugger = StubDebugger()
    replay_trace(debugger, events)
    kinds = Counter(kind for _, _, kind, _ in debugger.edges)
    assert kinds == {"channel": 6, "spawn": 2, "join": 2}
    for src, dst, kind, _ in debugger.edges:
        if kind == "channel":
            assert src.thread_id == "MainThread" and dst.thread_id in ("c0", "c1")


def test_looped_barrier_replays_one_hub_per_round():
    recorder = Recorder()
    gate = label(threading.Barrier(3), "gate")

    def loop():
        for _ in range(5):
            gate.wait()

    with instrument(recorder):
        threads = [threading.Thread(target=loop, name=f"t{i}") for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    events = [{"thread": thread, "tid": 0, "name": name, "ts": ts, "dur": 0.0,
               "depth": 0, "vars": None, "counter": False, "ref_tid": None}
              for thread, name, _, ts in recorder.calls if "gate" in name]
    debugger = StubDebugger()
    replay_trace(debugger, events)
    assert len(debugger.hubs) == 5
    for _, members in debugger.hubs:
        assert sorted(m.thread_id for m in members) == ["t0", "t1", "t2"]
        assert len({m.function_name for m in members}) == 1  # same round


def test_failing_sink_warns_but_never_breaks_the_program():
    def broken(name, args=None):
        raise ValueError("sink down")

    q = queue.Queue()
    with instrument(broken):
        with pytest.warns(RuntimeWarning, match="sink down"):
            q.put("x")
    assert q.get_nowait() == "x"


def test_unhashable_queue_subclass_still_works(rec):
    class Q(queue.Queue):
        def __eq__(self, other):
            return self is other  # defining __eq__ drops __hash__

    q = label(Q(), "q")
    q.put(1)
    q.get()
    assert rec.markers == ["SEND q#1", "RECV q#1"]


def _barrier_hubs(recorder, barrier_name):
    """Replay a barrier's markers; return each hub's member thread names."""
    events = [{"thread": thread, "tid": 0, "name": name, "ts": ts, "dur": 0.0,
               "depth": 0, "vars": None, "counter": False, "ref_tid": None}
              for thread, name, _, ts in recorder.calls if barrier_name in name]
    debugger = StubDebugger()
    replay_trace(debugger, events)
    return [sorted(m.thread_id for m in members) for _, members in debugger.hubs]


def test_unlabeled_barrier_does_not_hang():
    recorder = Recorder()

    def run():
        with instrument(recorder):
            threading.Barrier(1).wait()

    t = threading.Thread(target=run, daemon=True)  # a hang must not block pytest
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "Barrier.wait deadlocked under instrument()"
    arrive, depart = recorder.markers  # auto-named: barrier-<n>#1
    assert arrive.startswith("ARRIVE barrier-") and arrive.endswith("#1")
    assert depart == arrive.replace("ARRIVE", "DEPART")


def test_barrier_with_more_threads_than_parties_tags_real_rounds(rec):
    gate = label(threading.Barrier(2), "pair")
    threads = [threading.Thread(target=gate.wait, name=f"t{i}") for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    tags = {}  # thread -> (arrival tag, departure tag)
    for thread, name, _, _ in rec.calls:
        verb, tag = name.split(" ", 1)
        if verb in ("ARRIVE", "DEPART"):
            tags.setdefault(thread, []).append(tag)
    # each thread leaves the round it joined, and each round has 2 threads
    assert all(arrived == departed for arrived, departed in tags.values())
    assert sorted(Counter(a for a, _ in tags.values()).values()) == [2, 2]


def test_broken_then_reset_barrier_starts_a_fresh_round():
    recorder = Recorder()
    gate = label(threading.Barrier(3), "gate")

    outcomes = []

    def timed_out():
        try:
            gate.wait(timeout=0.05)
            outcomes.append("passed")
        except threading.BrokenBarrierError:
            outcomes.append("broken")

    with instrument(recorder):
        early = [threading.Thread(target=timed_out, name=f"early{i}") for i in range(2)]
        for t in early:
            t.start()
        for t in early:
            t.join()
        gate.reset()
        late = [threading.Thread(target=gate.wait, name=f"late{i}") for i in range(3)]
        for t in late:
            t.start()
        for t in late:
            t.join()

    assert outcomes == ["broken", "broken"]
    assert _barrier_hubs(recorder, "gate") == [["late0", "late1", "late2"]]
    assert "DEPART gate#1" not in recorder.markers  # the broken round
    assert not any(m.startswith("NOTIFY") for m in recorder.markers)  # reset's own


def test_nested_barrier_wait_does_not_steal_the_outer_tag(rec):
    inner = label(threading.Barrier(1), "inner")
    outer = label(threading.Barrier(1, action=inner.wait), "outer")
    outer.wait()
    assert rec.markers == ["ARRIVE outer#1", "DEPART outer#1"]
    inner.wait()  # round 2: the nested wait completed round 1, unreported
    assert rec.markers[2:] == ["ARRIVE inner#2", "DEPART inner#2"]


def test_broken_nested_barrier_reports_no_departure(rec):
    def boom():
        raise RuntimeError("action failed")

    gate = label(threading.Barrier(1, action=boom), "gate")
    with pytest.raises(RuntimeError):
        gate.wait()
    assert rec.markers == ["ARRIVE gate#1"]


def test_abort_is_silent_and_reset_starts_the_next_round(rec):
    gate = label(threading.Barrier(1), "gate")
    gate.wait()
    gate.abort()
    gate.reset()
    gate.wait()
    assert rec.markers == ["ARRIVE gate#1", "DEPART gate#1",
                           "ARRIVE gate#3", "DEPART gate#3"]


def test_resetting_an_idle_barrier_keeps_its_round(rec):
    gate = label(threading.Barrier(1), "gate")
    gate.reset()
    gate.wait()
    gate.reset()
    gate.wait()
    assert rec.markers == ["ARRIVE gate#1", "DEPART gate#1",
                           "ARRIVE gate#2", "DEPART gate#2"]


def test_failed_install_leaves_the_stdlib_untouched(monkeypatch):
    from rvdebugger import instrument as module

    original = queue.Queue.put
    patches = module._PATCHES + [(threading.Barrier, "no_such_method", module._silent)]
    monkeypatch.setattr(module, "_PATCHES", patches)
    with pytest.raises(KeyError):
        install(Recorder())
    assert queue.Queue.put is original
    monkeypatch.undo()
    install(Recorder())  # not left half-installed
    uninstall()


def test_failing_sink_is_harmless_even_when_warnings_are_errors():
    def broken(name, args=None):
        raise ValueError("sink down")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with instrument(broken):
            threading.Barrier(1).wait()  # must not raise


def test_sink_warning_points_at_the_calling_code():
    def broken(name, args=None):
        raise ValueError("sink down")

    q = queue.Queue()
    with instrument(broken):
        with pytest.warns(RuntimeWarning) as caught:
            q.put("x")
    assert caught[0].filename == __file__


def test_label_rejects_uninstrumented_objects():
    with pytest.raises(TypeError, match="cannot label"):
        label(threading.Lock(), "nope")
