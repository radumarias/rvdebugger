# rvdebugger
A small experimental toolkit for visualizing concurrent program execution in 3D using Rerun (https://rerun.io/) (rerun-sdk). Instead of reading thread logs or stack traces, you watch threads run as nodes, lines, and lock-pins laid out in space and time.

## Sample videos and specs

Sample videos and specs are available [here](https://drive.google.com/drive/folders/16biiLop1_xw1l9iQu_55u6xRU_f18CNv?usp=sharing).  

## Example of a deadlock

<img width="2552" height="1536" alt="Screenshot From 2026-06-16 12-11-30" src="https://github.com/user-attachments/assets/1dc6170e-6baf-43bc-bd7a-28f4db775dc2" />

## Examples of performance profiles files

https://github.com/jlfwong/speedscope/tree/main/sample

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# scripted live demos (each spawns the Rerun viewer)
python examples/lock.py       # clean lock acquire/use/release across two threads
python examples/deadlock.py   # deadlock: locks acquired in opposite orders
```

## Replaying profiler traces

`rvdebugger` can replay **Chrome Trace Event Format** JSON — the format
emitted by [viztracer](https://github.com/gaogaotiantian/viztracer),
`torch.profiler`, `chrome://tracing`, and others — as a 3D scene: one lane
per thread, steps indented by call depth, duration bars, and a `trace_time`
timeline that scrubs on the recorded event times. The default camera
(`frame_scene`) looks at the scene from the front, so it reads like a 3D
sequence diagram: lanes are columns and time runs up (it sets the viewer
layout: the 3D view plus a watch panel per thread with variables; older
rerun-sdk versions keep the default layout). Only marker steps and
plain functions are labeled; library methods (`Queue.get`,
`Thread._bootstrap`, ...) show their label on hover.

```bash
python examples/replay_trace.py                                # committed sample: producer + 3 workers
python examples/replay_trace.py examples/demo_lock_trace.json  # committed sample: locks + detected deadlock
python examples/replay_trace.py path/to/your_trace.json        # any Chrome trace
```

### Getting sample data

Two samples are committed (`examples/demo_trace.json`,
`examples/demo_lock_trace.json`). To regenerate them, or to record your own
program:

```bash
pip install viztracer

python examples/make_trace.py        # re-record the producer/consumer workload
python examples/make_lock_trace.py   # re-record the lock lifecycle + deadlock

# record any script of yours (CLI):
viztracer --log_func_args -o my_trace.json my_script.py
python examples/replay_trace.py my_trace.json
```

The same files also load in [speedscope](https://www.speedscope.app) and
[Perfetto](https://ui.perfetto.dev) for a 2D flamegraph view of identical data.

### Recording variables

Two channels feed the step labels and the per-thread `<thread>/vars` watch
panel in the viewer:

1. **Function arguments, on every call** — enable `log_func_args`:

   ```bash
   viztracer --log_func_args -o my_trace.json my_script.py
   ```

   or programmatically:

   ```python
   from viztracer import VizTracer

   tracer = VizTracer(output_file="my_trace.json", log_func_args=True)
   tracer.start()
   run_workload()
   tracer.stop()
   tracer.save()
   ```

   Every call event then carries its arguments (`args.func_args` in the
   JSON), and each replayed step shows them as `key=value` state.
   Arguments are captured at call entry and stringified by viztracer.

2. **Explicit variable samples** — call `log_var` at the points you care
   about (locals, computed values, anything not visible as an argument):

   ```python
   tracer.log_var("mutex1.owner", threading.current_thread().name)
   tracer.log_var("queue_size", work_queue.qsize())
   ```

   Samples ride along on the thread's next replayed step and update the
   watch panel, like a debugger watch expression sampled over time.
   `examples/make_lock_trace.py` uses this to track mutex ownership.

### Lock markers

The Chrome trace format has no lock semantics, so the replayer recognizes a
marker convention — instant events named `LOCK <mutex>`, `RELEASE <mutex>`,
`BLOCKED <mutex>`:

```python
ok = lock.acquire(timeout=0.03)
tracer.log_instant("LOCK mutex1" if ok else "BLOCKED mutex1")
...
lock.release()
tracer.log_instant("RELEASE mutex1")
```

Replay then draws the full lock story: elevated acquire/release pins,
colored hold spans, mutex boxes, orange steps while a lock is held, red
wait-duration bars on blocked attempts — and when two threads' lock waits
overlap while each held the lock the other wanted, a red **DEADLOCK
DETECTED** node linking the two blocked steps. `examples/make_lock_trace.py`
is a complete instrumented workload producing all of the above.

### Happens-before markers

Locks are only one way threads wait on each other. A second marker family
draws **causal arrows between thread lanes**, turning the scene into a
causality graph (it also covers message passing / actor systems):

| Markers | Meaning | Arrow |
| --- | --- | --- |
| `SEND <ch>` → `RECV <ch>` | channel / queue message | sender → receiver (gold) |
| `NOTIFY <cv>` → `WAKE <cv>` | condition variable | notifier → woken thread (orchid) |
| `SPAWN <thread>` | thread start | parent → child's first step (light gray) |
| `JOIN <thread>` | thread join | child's last step → joiner (gray) |
| `ARRIVE <b>` / `DEPART <b>` | barrier | every arrival → hub → every departure (turquoise) |

```python
tracer.log_instant(f"SEND jobs#{job_id}")   # log *before* put()
jobs.put((job_id, payload))
...
job_id, payload = jobs.get()
tracer.log_instant(f"RECV jobs#{job_id}")   # log *after* get()
```

Matching rules: sends and receives pair up FIFO per channel; an optional
`#<id>` suffix pins a receive to exactly the send with the same id (robust
when several consumers log out of order). A `WAKE` links from the latest
`NOTIFY` on that condvar. `SPAWN`/`JOIN` name the thread by its lane name or
numeric tid. Each barrier round gets one hub box above the lanes: a
`<b>#<round>` suffix names the round exactly; without one, a thread is in
round n+1 after its n-th `DEPART` (an arrival that never departed is
replaced by the thread's next one).

Live (non-trace) runs can draw the same arrows directly with
`VisualDebugger.add_edge(src_step, dst_step, kind, label)` and
`add_sync_node(name, kind, member_steps)`.

### Automatic instrumentation

Writing markers by hand is optional: `rvdebugger.instrument` patches
Python's threading primitives so an unmodified program emits them while
viztracer records:

```python
from viztracer import VizTracer
from rvdebugger.instrument import instrument, label

jobs = label(queue.Queue(), "jobs")   # optional: name it in the markers

tracer = VizTracer(output_file="trace.json")
tracer.start()
with instrument():                    # markers go to tracer.log_instant
    run_workload()
tracer.stop()
tracer.save()
```

| Primitive | Markers |
| --- | --- |
| `queue.Queue` / `LifoQueue` / `PriorityQueue` `put` / `get` | `SEND q#n` / `RECV q#n` (each message gets an id, so LIFO/priority order still links correctly) |
| `threading.Condition` `notify`, `notify_all` / `wait`, `wait_for` | `NOTIFY cv` / `WAKE cv` (timed-out waits report nothing) |
| `threading.Event` `set` / `wait` | `NOTIFY ev` / `WAKE ev` |
| `threading.Thread` `start` / `join` | `SPAWN name` / `JOIN name`, with the child's `tid` in args — which also names its lane (fixing viztracer's `Dummy-N` threads on Python 3.12+) |
| `threading.Barrier` `wait` | `ARRIVE b#round` / `DEPART b#round` (looped barriers group per round) |

Unlabeled primitives are named on their first marker, counting per kind
(`queue-1`, `queue-2`, `condition-1`, ...). Barrier rounds are counted
inside the barrier itself, so they stay exact with more threads than
parties; a wait that breaks or times out has no `DEPART`, and `reset()`
of a used barrier starts a new round. Synchronization the standard library does
*internally* (the condition inside a `Queue`, `Barrier`, `Event` or
`Semaphore`, a thread's start-up event, `Barrier.reset`/`abort`) is not reported, so only the
program's own shows up.
Pass any `sink(name, args)` callable to `instrument()` to send markers
somewhere other than viztracer; a sink that raises only produces a
warning. Barrier markers are emitted under the barrier's lock, so a sink
must not wait on the barrier it reports. Not covered: `queue.SimpleQueue` and other C-implemented
primitives, raw `_thread` threads, `multiprocessing`, asyncio. Known
limits: message ids follow item identity, so the *same* object queued by
several threads at once (a shared `None` sentinel) may be credited to the
wrong sender in a LIFO/priority queue; sync calls inside a `Barrier`
`action` callback go unreported.

`examples/make_sync_trace.py` records a plain producer/consumer workload
this way — no marker calls in the workload itself; replay the committed
sample with:

```bash
python examples/replay_trace.py examples/demo_sync_trace.json
```
