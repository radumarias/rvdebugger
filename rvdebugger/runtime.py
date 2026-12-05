"""Helpers to start the Rerun viewer and run threaded simulations."""

import threading

import rerun as rr
import rerun.blueprint as rrb


def init_viewer(app_id="concurrent_flow_debugger", *, spawn=True):
    """Initialize Rerun and prepare a clean right-handed, Y-up 3D scene."""
    rr.init(app_id, spawn=spawn)
    rr.log("", rr.ViewCoordinates.RIGHT_HAND_Y_UP)
    rr.log("world", rr.Clear(recursive=True))


def frame_scene(debugger, *, name="execution"):
    """Point the viewer's default camera at everything ``debugger`` drew.

    Looks at the scene from the front and a little to the side: thread
    lanes become columns, time runs up the screen, happens-before arrows
    cross between columns and lock pins stand out toward the viewer — a 3D
    sequence diagram. Call after the steps are logged (e.g. after a
    replay); without steps it does nothing. The camera stays free to move.

    This replaces the viewer's layout: the 3D view, plus a watch panel per
    thread that logged ``state=``. On rerun-sdk versions whose blueprint
    API lacks these camera controls, the default layout is kept.
    """
    if not debugger.steps:
        return
    xs = [s.x for s in debugger.steps]
    ys = [s.y for s in debugger.steps]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    width, height = max(xs) - min(xs) + 4.0, max(ys) - min(ys) + 4.0
    distance = 0.9 * max(height, width * 1.4) + 3.0  # fits the taller side
    try:
        view = rrb.Spatial3DView(
            name=name,
            origin="/",
            line_grid=False,  # the ground grid is edge-on from the front
            eye_controls=rrb.EyeControls3D(
                position=[cx + 0.35 * distance, cy - 0.1 * distance, distance],
                look_target=[cx, cy, 0.8],
                eye_up=[0.0, 1.0, 0.0],
            ),
        )
    except (AttributeError, TypeError):  # older rerun-sdk: keep its layout
        return
    watches = [rrb.TextDocumentView(origin=path, name=f"{thread} vars")
               for thread, path in debugger.watch_paths().items()]
    layout = rrb.Horizontal(view, rrb.Vertical(*watches),
                            column_shares=[3, 1]) if watches else view
    rr.send_blueprint(rrb.Blueprint(layout, collapse_panels=False))


def run_simulation(debugger, *tasks,
                   start_message="Starting concurrent execution visualization...",
                   done_message="Execution complete. Check the rerun viewer for visualization."):
    """Run each task function in its own thread, each called as ``task(debugger)``.

    Blocks until every thread has finished. Pass ``start_message=None`` or
    ``done_message=None`` to silence the console output.
    """
    threads = [threading.Thread(target=task, args=(debugger,)) for task in tasks]

    if start_message:
        print(start_message)
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if done_message:
        print(done_message)
