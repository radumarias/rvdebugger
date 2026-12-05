"""Tests for happens-before edge replay in rvdebugger.trace."""

import json
import os
import sys
from collections import Counter

import pytest

# Make the repo-root ``rvdebugger`` package importable without installing.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from rvdebugger import StepNode, SyncNode, load_chrome_trace, replay_trace  # noqa: E402

SYNC_TRACE = os.path.join(REPO_ROOT, "examples", "demo_sync_trace.json")


class StubDebugger:
    """Records steps, edges and sync nodes instead of drawing them."""

    def __init__(self):
        self.steps = []
        self.edges = []
        self.hubs = []

    def add_step(self, thread_id, function_name, *, timestamp=None, depth=0, **_):
        step = StepNode(thread_id=thread_id, step_id=len(self.steps),
                        function_name=function_name, x=0.0, y=0.0,
                        timestamp=timestamp, depth=depth)
        self.steps.append(step)
        return step

    def add_edge(self, src, dst, kind, label=None):
        self.edges.append((src, dst, kind, label))

    def add_sync_node(self, name, kind, members, *, z=1.2):
        node = SyncNode(name=name, kind=kind, x=0.0, y=0.0,
                        timestamp=max(m.timestamp for m in members), z=z)
        self.hubs.append((node, list(members)))
        return node

    def named(self, kind):
        """Edges of ``kind`` as (src label, dst label) pairs."""
        return [(_name(src), _name(dst)) for src, dst, k, _ in self.edges if k == kind]


def _name(node):
    if isinstance(node, SyncNode):
        return f"hub:{node.name}"
    return f"{node.thread_id}:{node.function_name}"


def _events(*rows):
    """Build replayable events from (thread, name) rows, 1 ms apart."""
    tids = {}
    return [{"thread": thread, "tid": tids.setdefault(thread, 100 + len(tids)),
             "name": name, "ts": i * 0.001, "dur": 0.0, "depth": 0,
             "vars": None, "counter": False}
            for i, (thread, name) in enumerate(rows)]


def _replay(*rows):
    debugger = StubDebugger()
    replay_trace(debugger, _events(*rows))
    return debugger


def test_channel_matches_fifo():
    dbg = _replay(("p", "SEND q"), ("p", "SEND q"), ("a", "RECV q"), ("b", "RECV q"))
    pairs = [(s.step_id, d.thread_id) for s, d, _, _ in dbg.edges]
    assert pairs == [(0, "a"), (1, "b")]
    assert all(kind == "channel" and label == "q" for _, _, kind, label in dbg.edges)


def test_channel_message_ids_survive_out_of_order_receives():
    dbg = _replay(("p", "SEND q#1"), ("p", "SEND q#2"),
                  ("b", "RECV q#2"), ("a", "RECV q#1"))
    assert dbg.named("channel") == [("p:send q#2", "b:recv q#2"),
                                    ("p:send q#1", "a:recv q#1")]
    assert {label for *_, label in dbg.edges} == {"q"}


def test_receive_recorded_before_its_send_still_links():
    dbg = _replay(("c", "RECV q"), ("p", "SEND q"))
    assert dbg.named("channel") == [("p:send q", "c:recv q")]


def test_condvar_wake_links_latest_notify():
    dbg = _replay(("a", "NOTIFY cv"), ("b", "NOTIFY cv"), ("c", "WAKE cv"),
                  ("d", "WAKE cv"))
    assert dbg.named("condvar") == [("b:notify cv", "c:wake cv"),
                                    ("b:notify cv", "d:wake cv")]


def test_wake_recorded_before_notify_still_links():
    dbg = _replay(("w", "WAKE cv"), ("n", "NOTIFY cv"))
    assert dbg.named("condvar") == [("n:notify cv", "w:wake cv")]


def test_spawn_links_to_first_child_step_and_join_from_last():
    dbg = _replay(("main", "SPAWN worker"), ("worker", "work"),
                  ("worker", "more"), ("main", "JOIN worker"))
    assert dbg.named("spawn") == [("main:spawn worker", "worker:work")]
    assert dbg.named("join") == [("worker:more", "main:join worker")]


def test_spawn_after_child_started_links_back_to_child_start():
    dbg = _replay(("worker", "work"), ("main", "SPAWN worker"))
    assert dbg.named("spawn") == [("main:spawn worker", "worker:work")]


def test_spawn_and_join_resolve_numeric_tids():
    dbg = _replay(("main", "work"), ("worker", "work"),
                  ("main", "SPAWN 101"), ("main", "JOIN tid-101"))
    assert dbg.named("spawn") == [("main:spawn worker", "worker:work")]
    assert dbg.named("join") == [("worker:work", "main:join worker")]


def test_barrier_draws_one_hub_per_generation():
    dbg = _replay(("a", "ARRIVE b"), ("c", "ARRIVE b"),
                  ("a", "DEPART b"), ("c", "DEPART b"),
                  ("a", "ARRIVE b"), ("c", "ARRIVE b"), ("c", "DEPART b"))
    assert len(dbg.hubs) == 2
    assert [len(members) for _, members in dbg.hubs] == [2, 2]
    assert dbg.named("barrier") == [
        ("a:arrive b", "hub:b"), ("c:arrive b", "hub:b"),
        ("hub:b", "a:depart b"), ("hub:b", "c:depart b"),
        ("a:arrive b", "hub:b"), ("c:arrive b", "hub:b"),
        ("hub:b", "c:depart b"),
    ]


def test_markers_replay_despite_min_duration():
    debugger = StubDebugger()
    drawn = replay_trace(debugger, _events(("p", "SEND q"), ("p", "noise"),
                                           ("c", "RECV q")),
                         min_duration=1.0)
    assert drawn == 2
    assert len(debugger.edges) == 1


def test_demo_sync_trace_edges():
    debugger = StubDebugger()
    replay_trace(debugger, load_chrome_trace(SYNC_TRACE), min_duration=0.001)
    kinds = Counter(kind for _, _, kind, _ in debugger.edges)
    # 5 jobs + 2 stop messages; 3 spawns/joins; 2 arrivals + 2 departures
    assert kinds == {"channel": 7, "spawn": 3, "join": 3, "barrier": 4, "condvar": 1}
    for src, dst, kind, _ in debugger.edges:
        if kind in ("channel", "condvar"):
            assert src.thread_id != dst.thread_id
            assert src.timestamp <= dst.timestamp


def test_visual_debugger_draws_edges_in_rerun():
    rr = pytest.importorskip("rerun")
    from rvdebugger import VisualDebugger

    rr.init("rvdebugger_test", spawn=False)
    rr.memory_recording()
    debugger = VisualDebugger(step_delay=0)
    replay_trace(debugger, load_chrome_trace(SYNC_TRACE), min_duration=0.001)
    assert len(debugger.edges) == 18
    hubs = [dst for _, dst, kind, _ in debugger.edges
            if kind == "barrier" and isinstance(dst, SyncNode)]
    assert hubs and all(h.z > 0 for h in hubs)


def test_looped_barrier_without_rounds_groups_per_thread_visits():
    # A leaves round 1 and arrives at round 2 before B logs its departure.
    dbg = _replay(("A", "ARRIVE b"), ("B", "ARRIVE b"), ("A", "DEPART b"),
                  ("A", "ARRIVE b"), ("B", "DEPART b"), ("B", "ARRIVE b"),
                  ("A", "DEPART b"), ("B", "DEPART b"))
    assert [[m.thread_id for m in members] for _, members in dbg.hubs] == [
        ["A", "B"], ["A", "B"]]
    assert Counter(kind for *_, kind, _ in dbg.edges) == {"barrier": 8}


def test_barrier_round_suffix_groups_exactly():
    dbg = _replay(("A", "ARRIVE b#1"), ("B", "ARRIVE b#1"), ("A", "DEPART b#1"),
                  ("A", "ARRIVE b#2"), ("B", "DEPART b#1"), ("B", "ARRIVE b#2"),
                  ("B", "DEPART b#2"), ("A", "DEPART b#2"))
    assert [[m.function_name for m in members] for _, members in dbg.hubs] == [
        ["arrive b#1", "arrive b#1"], ["arrive b#2", "arrive b#2"]]
    assert {node.name for node, _ in dbg.hubs} == {"b"}


def test_stale_wake_is_not_tied_to_a_later_notify():
    events = _events(("w", "WAKE cv"), ("n", "NOTIFY cv"))
    events[1]["ts"] = 0.5  # long after the wake: not its cause
    debugger = StubDebugger()
    replay_trace(debugger, events)
    assert debugger.edges == []


def test_loader_drops_instrumentation_helpers_but_keeps_markers(tmp_path):
    inst = "/x/rvdebugger/instrument.py"
    trace = {"traceEvents": [
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 1,
         "args": {"name": "main"}},
        {"ph": "X", "name": "work (app.py:1)", "pid": 1, "tid": 1,
         "ts": 0, "dur": 100},
        # call wrapper: dropped itself, its real call is kept
        {"ph": "X", "name": f"_reporting.<locals>.wrapper ({inst}:9)",
         "pid": 1, "tid": 1, "ts": 10, "dur": 50},
        {"ph": "X", "name": "Queue.get (queue.py:1)", "pid": 1, "tid": 1,
         "ts": 11, "dur": 30},
        # helper: dropped with everything it calls, marker instant kept
        {"ph": "X", "name": f"_emit ({inst}:5)", "pid": 1, "tid": 1,
         "ts": 45, "dur": 10},
        {"ph": "X", "name": "warn (warnings.py:1)", "pid": 1, "tid": 1,
         "ts": 46, "dur": 5},
        {"ph": "i", "name": "RECV q#1", "pid": 1, "tid": 1, "ts": 47},
    ]}
    path = tmp_path / "t.json"
    path.write_text(json.dumps(trace))
    events = load_chrome_trace(str(path))
    assert [(e["name"].split(" (")[0], e["depth"]) for e in events] == [
        ("work", 0), ("Queue.get", 1), ("RECV q#1", 1)]


def test_broken_untagged_wait_does_not_shift_later_rounds():
    # A's first wait breaks (no DEPART); then A and B meet twice.
    dbg = _replay(("A", "ARRIVE b"),
                  ("A", "ARRIVE b"), ("B", "ARRIVE b"), ("A", "DEPART b"),
                  ("B", "DEPART b"),
                  ("A", "ARRIVE b"), ("B", "ARRIVE b"), ("B", "DEPART b"),
                  ("A", "DEPART b"))
    hubs = [[m.thread_id for m in members] for _, members in dbg.hubs]
    assert hubs == [["A", "B"], ["A", "B"]]
    first_round = dbg.hubs[0][1]
    assert first_round[0].step_id == 1  # A's retry, not the broken arrival


def test_wake_logged_shortly_before_its_notify_links():
    events = _events(("w", "WAKE cv"), ("n", "NOTIFY cv"))
    events[1]["ts"] = events[0]["ts"] + 0.003  # inside the skew window
    debugger = StubDebugger()
    replay_trace(debugger, events)
    assert debugger.named("condvar") == [("n:notify cv", "w:wake cv")]
