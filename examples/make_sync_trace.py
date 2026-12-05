#!/usr/bin/env python3
"""Generate demo_sync_trace.json: happens-before edges between threads.

A real producer/consumer workload, recorded by viztracer with
``rvdebugger.instrument`` active — the workload itself is plain threading
code with no marker calls; the instrumentation emits every happens-before
marker ``rvdebugger.trace.replay_trace`` draws:

1. the main thread spawns ``producer``, ``consumer-1`` and ``consumer-2``
   (``Thread.start`` → ``SPAWN <thread>``);
2. ``producer`` sends jobs over a queue, consumers receive them
   (``Queue.put``/``get`` → ``SEND jobs#<n>`` → ``RECV jobs#<n>``);
3. both consumers meet at a barrier once the queue drains
   (``Barrier.wait`` → ``ARRIVE drained#1`` / ``DEPART drained#1``);
4. ``consumer-1`` flushes results and notifies ``consumer-2``, which waits
   on a condition variable (``notify_all``/``wait`` → ``NOTIFY done`` →
   ``WAKE done``);
5. the main thread joins all three (``Thread.join`` → ``JOIN <thread>``).

Replay with: python examples/replay_trace.py examples/demo_sync_trace.json

Run with: python examples/make_sync_trace.py   (needs: pip install viztracer)
"""

import json
import os
import queue
import sys
import threading
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)  # make ``rvdebugger`` importable when run directly

from rvdebugger.instrument import instrument, label  # noqa: E402

OUTPUT = os.path.join(REPO_ROOT, "examples", "demo_sync_trace.json")
N_JOBS = 5
CONSUMERS = ("consumer-1", "consumer-2")

# label() names each primitive in its markers (default: queue-1, ...).
jobs = label(queue.Queue(), "jobs")
done = label(threading.Condition(), "done")
drained = label(threading.Barrier(len(CONSUMERS)), "drained")
flushed = False


def make_job(i):
    time.sleep(0.004)
    return f"job-{i}"


def handle(job):
    time.sleep(0.006)


def flush():
    time.sleep(0.005)


def report():
    time.sleep(0.003)


def producer():
    for i in range(N_JOBS):
        payload = make_job(i)
        jobs.put(payload)
    for _ in CONSUMERS:  # one stop message per consumer
        jobs.put(None)


def drain():
    while True:
        payload = jobs.get()
        if payload is None:
            return
        handle(payload)


def consumer(role):
    global flushed
    drain()
    drained.wait()
    if role == "flush":
        flush()
        with done:
            flushed = True
            done.notify_all()
    else:
        with done:
            while not flushed:
                done.wait()
        report()


def run_workload():
    threads = [threading.Thread(target=producer, name="producer")]
    threads += [threading.Thread(target=consumer, args=(role,), name=name)
                for name, role in zip(CONSUMERS, ("flush", "report"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def tidy_trace(path):
    """Drop local paths from the saved trace, in place.

    Source locations are made repo-relative, and viztracer's
    ``file_info`` (embedded source code with absolute paths, unused by the
    replayer) is dropped, so the committed sample does not leak the local
    checkout.
    """
    with open(path) as f:
        data = json.load(f)
    data.pop("file_info", None)
    for ev in data["traceEvents"]:
        if isinstance(ev.get("name"), str):
            ev["name"] = ev["name"].replace(REPO_ROOT + os.sep, "")
    with open(path, "w") as f:
        json.dump(data, f)


def main():
    try:
        from viztracer import VizTracer
    except ImportError:
        sys.exit("viztracer is required to generate the trace: pip install viztracer")

    tracer = VizTracer(output_file=OUTPUT, max_stack_depth=12,
                       ignore_c_function=True, ignore_frozen=True, verbose=0)
    tracer.start()
    with instrument():  # markers go to the running tracer's log_instant
        run_workload()
    tracer.stop()
    tracer.save()
    tidy_trace(OUTPUT)
    print(f"trace saved to {OUTPUT}")


if __name__ == "__main__":
    main()
