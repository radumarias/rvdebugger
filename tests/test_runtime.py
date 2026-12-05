"""Tests for the viewer helpers: default camera framing and label filtering."""

import os
import sys

import pytest

# Make the repo-root ``rvdebugger`` package importable without installing.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

rr = pytest.importorskip("rerun")

from rvdebugger import VisualDebugger, frame_scene  # noqa: E402
from rvdebugger import runtime  # noqa: E402


@pytest.fixture
def recording():
    rr.init("rvdebugger_runtime_test", spawn=False)
    rr.memory_recording()


def test_frame_scene_aims_at_the_middle_of_the_steps(recording, monkeypatch):
    sent = []
    monkeypatch.setattr(runtime.rr, "send_blueprint", sent.append)
    debugger = VisualDebugger(step_delay=0, thread_spacing=10.0)
    for thread in ("a", "b"):
        for i in range(5):
            debugger.add_step(thread, f"f{i}", timestamp=float(i))
    frame_scene(debugger)
    assert len(sent) == 1
    eye = sent[0].root_container.contents[0].properties["EyeControls3D"]
    target = eye.look_target.as_arrow_array().to_pylist()[0]
    position = eye.position.as_arrow_array().to_pylist()[0]
    assert target[:2] == pytest.approx([5.0, 4.0])  # lanes 0..10, steps 0..8
    assert position[2] > 10  # in front of the execution plane


def test_frame_scene_without_steps_does_nothing(recording, monkeypatch):
    sent = []
    monkeypatch.setattr(runtime.rr, "send_blueprint", sent.append)
    frame_scene(VisualDebugger(step_delay=0))
    assert sent == []


def test_frame_scene_keeps_a_watch_panel_per_thread_with_state(recording, monkeypatch):
    sent = []
    monkeypatch.setattr(runtime.rr, "send_blueprint", sent.append)
    debugger = VisualDebugger(step_delay=0)
    debugger.add_step("a", "f", state={"x": 1})
    debugger.add_step("b", "g")  # no state: no panel
    frame_scene(debugger)
    view, watches = sent[0].root_container.contents
    assert isinstance(view, rr.blueprint.Spatial3DView)
    assert [w.origin for w in watches.contents] == ["thread_a/vars"]
    assert all(isinstance(w, rr.blueprint.TextDocumentView) for w in watches.contents)


def test_frame_scene_keeps_the_default_layout_on_older_rerun(recording, monkeypatch):
    sent = []
    monkeypatch.setattr(runtime.rr, "send_blueprint", sent.append)

    def old_eye_controls(**kwargs):  # rerun-sdk 0.24 has no position=
        raise TypeError("unexpected keyword argument 'position'")

    monkeypatch.setattr(runtime.rrb, "EyeControls3D", old_eye_controls)
    debugger = VisualDebugger(step_delay=0)
    debugger.add_step("a", "f")
    frame_scene(debugger)  # must not raise
    assert sent == []


def test_label_filter_decides_which_labels_show(recording, monkeypatch):
    shown = {}
    original = rr.Points3D

    def points(*args, labels=None, show_labels=None, **kwargs):
        if labels:
            shown[labels[0]] = show_labels
        return original(*args, labels=labels, show_labels=show_labels, **kwargs)

    monkeypatch.setattr(rr, "Points3D", points)
    debugger = VisualDebugger(step_delay=0,
                              label_filter=lambda s: s.function_name.startswith("send"))
    debugger.add_step("t", "Queue.get")
    debugger.add_step("t", "send jobs#1")
    assert shown == {"Queue.get": False, "send jobs#1": True}


def test_edges_float_above_the_plane_and_stop_short_of_steps(recording, monkeypatch):
    drawn = []
    original = rr.Arrows3D

    def arrows(**kwargs):
        drawn.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(rr, "Arrows3D", arrows)
    debugger = VisualDebugger(step_delay=0)
    a = debugger.add_step("a", "send q")
    b = debugger.add_step("b", "recv q")
    debugger.add_edge(a, b, "channel")
    (origin,), (vector,) = drawn[0]["origins"], drawn[0]["vectors"]
    tip = [o + v for o, v in zip(origin, vector)]
    assert origin[2] > 0.3 and tip[2] > 0.3  # in front of bars and spheres
    gap = sum((t - p) ** 2 for t, p in zip(tip, [b.x, b.y, origin[2]])) ** 0.5
    assert gap > 0.3  # the head ends outside the destination sphere
