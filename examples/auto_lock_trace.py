#!/usr/bin/env python3
"""Generate auto_lock_trace.json using automatic lock instrumentation.

Demonstrates the same two-phase clean + deadlock workload as
``examples/make_lock_trace.py``, using plain ``threading.Lock()`` calls and
``threading.Barrier(2)`` with zero manual ``log_instant`` or ``log_var`` calls.

``rvdebugger.instrument(tracer=tracer)`` monkeypatches ``threading`` primitives
before the locks are created so ``LOCK <name>``, ``RELEASE <name>``, and
``BLOCKED <name>`` markers are emitted automatically. You can also trace a
completely unmodified script via the VizTracer plugin::

    viztracer --plugins rvdebugger.vizplugin --ignore_c_function \\
        --log_func_args -o my_trace.json my_script.py

Run with: python examples/auto_lock_trace.py   (needs: pip install viztracer)
Replay with: python examples/replay_trace.py examples/auto_lock_trace.json
"""

import json
import os
import sys
import threading
import time

# Make the repo-root ``rvdebugger`` package importable when run directly.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rvdebugger
from rvdebugger.trace import rename_dummy_threads

OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_lock_trace.json")
LOCK_TIMEOUT = 0.03  # seconds before a blocked acquire gives up


def prepare():
    time.sleep(0.004)


def work(duration):
    time.sleep(duration)


def clean_phase(lock):
    """Acquire -> work -> release: the well-behaved lock lifecycle."""
    with lock:
        work(0.008)


def deadlock_phase(held, wanted, ready):
    """Hold one mutex, then want the other — the classic lock cycle."""
    held.acquire()
    try:
        work(0.005)
        ready.wait()  # both threads now hold their first mutex: cycle is closed
        got = wanted.acquire(timeout=LOCK_TIMEOUT)
        ready.wait()  # keep holding until both attempts resolve: both must block
        if got:
            wanted.release()
    finally:
        held.release()


def task_a(mutex1, mutex2, ready):
    prepare()
    clean_phase(mutex1)
    work(0.004)
    deadlock_phase(mutex1, mutex2, ready)


def task_b(mutex1, mutex2, ready):
    prepare()
    clean_phase(mutex2)
    work(0.004)
    deadlock_phase(mutex2, mutex1, ready)


def run_workload():
    mutex1 = threading.Lock()
    mutex2 = threading.Lock()
    ready = threading.Barrier(2)
    threads = [
        threading.Thread(target=task_a, args=(mutex1, mutex2, ready), name="task_a"),
        threading.Thread(target=task_b, args=(mutex1, mutex2, ready), name="task_b"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def fix_thread_names(path):
    """Repair ``Dummy-N`` thread names in the saved JSON, in place."""
    with open(path) as f:
        data = json.load(f)
    rename_dummy_threads(data["traceEvents"])
    with open(path, "w") as f:
        json.dump(data, f)


def main():
    try:
        from viztracer import VizTracer
    except ImportError:
        sys.exit("viztracer is required to generate the trace: pip install viztracer")

    tracer = VizTracer(
        output_file=OUTPUT,
        max_stack_depth=12,
        ignore_c_function=True,
        ignore_frozen=True,
        log_func_args=True,
        verbose=0,
    )
    with rvdebugger.instrument(tracer=tracer):
        tracer.start()
        run_workload()
        tracer.stop()
    tracer.save()
    fix_thread_names(OUTPUT)
    print(
        f"trace saved to {OUTPUT}\n"
        f"replay with: python examples/replay_trace.py {OUTPUT}"
    )


if __name__ == "__main__":
    main()
