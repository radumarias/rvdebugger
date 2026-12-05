"""Load and replay Chrome Trace Event Format JSON onto a VisualDebugger.

Works with the ``traceEvents`` JSON emitted by viztracer, ``torch.profiler``,
``chrome://tracing``, and other Trace Event Format producers. Replayed
events: complete events (``ph: "X"``), matched begin/end pairs
(``ph: "B"``/``"E"``), and instant events (``ph: "i"``, zero duration).
``thread_name`` metadata events label the lanes; everything else is skipped.

Lock semantics: the Trace Event Format has no notion of locks, so this
module uses a marker convention — events named ``LOCK <mutex>``,
``RELEASE <mutex>``, or ``BLOCKED <mutex>`` (however produced; e.g.
viztracer's ``log_instant``) are replayed as lock operations, driving the
debugger's lock pins, spans, and mutex boxes. See
``examples/make_lock_trace.py`` for a workload instrumented this way.

Happens-before edges: a second marker family draws causal arrows between
thread lanes — ``SEND <ch>`` → ``RECV <ch>`` (channels/queues, matched
FIFO, or exactly via a ``<ch>#<msg id>`` suffix), ``NOTIFY <cv>`` →
``WAKE <cv>`` (condition variables), ``SPAWN <thread>`` /
``JOIN <thread>`` (thread lifecycle; ``<thread>`` is a lane name or a
numeric tid), and ``ARRIVE <b>`` / ``DEPART <b>`` (barriers, drawn
through a shared hub per round). :mod:`rvdebugger.instrument` emits all of
them automatically; see ``examples/make_sync_trace.py``.
"""

import json
import re
import ast
from collections import defaultdict, deque

import rerun as rr

_DUMMY_NAME = re.compile(r"^Dummy-\d+$")
# Frames of rvdebugger.instrument: plumbing, not user code.
_INSTRUMENT_FRAME = re.compile(r"rvdebugger[/\\]instrument\.py")
# A WAKE may be logged this long (seconds) before the NOTIFY that caused it
# (hand-written markers logged after the call); an older pending WAKE has no
# recorded cause and is left unlinked rather than tied to a later NOTIFY.
_WAKE_SKEW = 0.01
_THREAD_REF = re.compile(r"^(SPAWN|JOIN)\s+(.+)$")


def rename_dummy_threads(raw_events):
    """Rename ``Dummy-N`` thread_name metadata to each thread's entry function.

    viztracer on Python 3.12+ cannot capture ``threading.Thread`` names and
    records helper threads as ``Dummy-N``. Each such thread is renamed to its
    entry point — the longest complete event outside ``threading.py`` — with
    ``-2``/``-3`` suffixes on duplicates, so lanes stay readable in any Trace
    Event viewer. Mutates and returns ``raw_events``.
    """
    entry = {}  # (pid, tid) -> (dur, function short name)
    for ev in raw_events:
        if ev.get("ph") != "X" or "threading.py" in ev.get("name", ""):
            continue
        key = (ev.get("pid"), ev.get("tid"))
        if ev.get("dur", 0) > entry.get(key, (0,))[0]:
            entry[key] = (ev["dur"], _short_name(ev.get("name", "?")))

    used = {}
    for ev in raw_events:
        if ev.get("ph") != "M" or ev.get("name") != "thread_name":
            continue
        args = ev.get("args", {})
        key = (ev.get("pid"), ev.get("tid"))
        if _DUMMY_NAME.match(args.get("name", "")) and key in entry:
            base = entry[key][1]
            used[base] = used.get(base, 0) + 1
            args["name"] = base if used[base] == 1 else f"{base}-{used[base]}"
    return raw_events


def load_chrome_trace(path):
    """Parse the trace at ``path`` into replayable events, sorted by start time.

    Returns a list of dicts with keys ``thread`` (thread name, or ``tid-N``
    when unnamed), ``tid`` (the recorded thread id), ``name``, ``ts``
    (start, seconds), ``dur`` (seconds), ``depth`` (0-based call-stack
    depth, recovered from event nesting), ``vars`` (dict or None),
    ``counter`` (True for standalone variable updates), and ``ref_tid``
    (see below). ``ts``/``dur`` are converted from the format's microseconds.
    ``Dummy-N`` thread names are repaired via :func:`rename_dummy_threads`.

    Variables: function arguments recorded in ``args.func_args`` (viztracer's
    ``log_func_args=True``) become the event's ``vars``; variable samples —
    counter events (``ph: "C"``, viztracer ``log_var`` with numbers) and
    ``log_var`` instants carrying ``args.object`` — become ``counter``
    events whose ``vars`` hold the sampled values.

    Thread references: a ``SPAWN``/``JOIN`` instant whose ``args`` carry the
    child's ``tid`` (as :mod:`rvdebugger.instrument` emits) gets it as
    ``ref_tid``, and a ``SPAWN`` names that thread's lane — overriding
    ``thread_name`` metadata, which viztracer records as ``Dummy-N`` on
    Python 3.12+. :mod:`rvdebugger.instrument`'s own frames are dropped
    with everything they call — except its call wrappers, whose child is
    the program's real call (``Queue.get``, ...) — while marker instants
    inside them are kept.
    """
    with open(path) as f:
        data = json.load(f)
    raw = data["traceEvents"] if isinstance(data, dict) else data
    rename_dummy_threads(raw)

    thread_names = {}
    spawn_names = {}  # (pid, tid) -> name given by a SPAWN marker's args
    # (pid, tid) -> [(ts_us, dur_us, name, vars, counter, ref_tid)]
    per_thread = defaultdict(list)
    open_stacks = defaultdict(list)  # (pid, tid) -> [(name, ts_us)] for B/E

    for ev in sorted(raw, key=lambda e: e.get("ts", 0)):
        ph = ev.get("ph")
        key = (ev.get("pid", 0), ev.get("tid", 0))
        args = ev.get("args")
        func_args = args.get("func_args") if isinstance(args, dict) else None
        if func_args:
            func_args = {k: _coerce(v) for k, v in func_args.items()}
        if ph == "X":
            per_thread[key].append((ev["ts"], ev.get("dur", 0),
                                    ev.get("name", "?"), func_args, False, None))
        elif ph == "i":
            name = ev.get("name", "?")
            if isinstance(args, dict) and set(args) == {"object"}:
                # viztracer log_var with a non-numeric value
                per_thread[key].append((ev["ts"], 0, name,
                                        {name: _coerce(args["object"])}, True, None))
                continue
            ref = _THREAD_REF.match(name)
            ref_tid = args.get("tid") if ref and isinstance(args, dict) else None
            if ref_tid is not None and ref.group(1) == "SPAWN":
                spawn_names[(key[0], ref_tid)] = ref.group(2).strip()
            per_thread[key].append((ev["ts"], 0, name, func_args, False, ref_tid))
        elif ph == "C" and isinstance(args, dict):
            name = ev.get("name", "?")
            values = args if len(args) > 1 else {name: next(iter(args.values()))}
            per_thread[key].append((ev["ts"], 0, name, values, True, None))
        elif ph == "B":
            open_stacks[key].append((ev.get("name", "?"), ev["ts"]))
        elif ph == "E" and open_stacks[key]:
            name, start = open_stacks[key].pop()
            per_thread[key].append((start, ev["ts"] - start, name, None, False, None))
        elif ph == "M" and ev.get("name") == "thread_name":
            thread_names[key] = ev.get("args", {}).get("name", "")

    events = []
    seen_names = set()
    for key, complete in per_thread.items():
        label = spawn_names.get(key) or thread_names.get(key) or f"tid-{key[1]}"
        if label in seen_names:  # disambiguate duplicate thread names
            label = f"{label}-{key[1]}"
        seen_names.add(label)

        # Parents sort before their children ((ts, -dur)); depth = how many
        # enclosing events are still open when this one starts.
        ends = []
        drop_until = None  # end of an instrumentation helper's subtree
        for ts, dur, name, ev_vars, counter, ref_tid in sorted(
                complete, key=lambda e: (e[0], -e[1])):
            if drop_until is not None and ts >= drop_until:
                drop_until = None
            if _INSTRUMENT_FRAME.search(name):
                if not _short_name(name).endswith("wrapper"):
                    drop_until = max(drop_until or 0, ts + dur)
                continue
            if drop_until is not None and dur > 0:
                continue  # called by an instrumentation helper; instants stay
            while ends and ends[-1] <= ts:
                ends.pop()
            events.append({
                "thread": label,
                "tid": key[1],
                "name": name,
                "ts": ts / 1e6,
                "dur": dur / 1e6,
                "depth": len(ends),
                "vars": ev_vars,
                "counter": counter,
                "ref_tid": ref_tid,
            })
            ends.append(ts + dur)

    events.sort(key=lambda e: e["ts"])
    return events


def _coerce(value):
    """Best effort recovery for viztracer's repr()-style values via ast.literal_eval"""
    if not isinstance(value, str):
        return value
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return value

def _short_name(name):
    """Strip viztracer-style ``func (/path/file.py:12)`` location suffixes."""
    return name.split(" (")[0]


_LOCK_MARKER = re.compile(r"^(LOCK|RELEASE|BLOCKED)\s+(.+)$")

# A successful LOCK that waited at least this long (seconds) counts as a
# contended wait for deadlock detection — the acquire may only have
# succeeded because the other side timed out and backed off.
_CONTENDED_WAIT = 0.001


def _holder_during(intervals, start, end):
    """Thread holding the lock at some point within [start, end], if any."""
    for thread, h_start, h_end in intervals:
        if h_start <= end and (h_end is None or h_end >= start):
            return thread
    return None


def _draw_deadlock(step_a, step_b):
    """Mark two mutually-blocked steps with a red deadlock node and links."""
    x = (step_a.x + step_b.x) / 2
    y = (step_a.y + step_b.y) / 2
    tag = re.sub(r"[^\w-]", "_", f"{step_a.thread_id}_{step_b.thread_id}")
    rr.log(
        f"deadlock_{tag}",
        rr.Points3D(positions=[[x, y, 1.2]], radii=[0.35],
                    colors=[[255, 0, 0]], labels=["DEADLOCK DETECTED"]),
    )
    rr.log(
        f"deadlock_{tag}/links",
        rr.LineStrips3D(
            strips=[[[step_a.x, step_a.y, 0.0], [x, y, 1.2]],
                    [[step_b.x, step_b.y, 0.0], [x, y, 1.2]]],
            colors=[[255, 0, 0]], radii=[0.05],
        ),
    )


_SYNC_MARKER = re.compile(r"^(SEND|RECV|NOTIFY|WAKE|SPAWN|JOIN|ARRIVE|DEPART)\s+(.+)$")


class _HappensBefore:
    """Match happens-before marker pairs during a replay and draw the edges.

    Each method takes the marker's freshly drawn step. Matching rules:

    * ``SEND``/``RECV`` pair up FIFO per channel; a ``RECV`` recorded before
      its ``SEND`` (instants logged after the queue operation can race)
      waits for the next ``SEND``. A ``#<id>`` suffix (``SEND jobs#7``)
      pairs a receive with exactly the send carrying the same id; the
      arrow is labeled with the bare channel name.
    * ``WAKE`` links from the latest ``NOTIFY`` on the same condvar
      (``notify_all`` wakes many); a ``WAKE`` with no ``NOTIFY`` yet links
      to the next one only if it comes within ``_WAKE_SKEW`` seconds.
    * ``SPAWN t`` links to thread ``t``'s first drawn step (now, or when it
      appears); ``JOIN t`` links from ``t``'s last drawn step.
    * Barrier ``ARRIVE``s collect per round; the round's first ``DEPART``
      draws the hub (arrivals → hub) and every ``DEPART`` links hub → step.
      Rounds come from a ``<b>#<round>`` suffix (as instrumentation emits);
      without one, a thread is in round n+1 after its n-th ``DEPART`` (an
      arrival that never departed — a broken wait — is replaced by the
      thread's next one), which holds when every thread takes part in every
      round.
    """

    def __init__(self, debugger, events):
        self.debugger = debugger
        self.threads = {ev["thread"] for ev in events}
        self.tid_label = {str(ev["tid"]): ev["thread"]
                          for ev in events if "tid" in ev}
        self.first = {}                   # thread -> first drawn step
        self.last = {}                    # thread -> last drawn step
        self.sends = defaultdict(deque)   # channel -> unmatched SEND steps
        self.recvs = defaultdict(deque)   # channel -> RECVs awaiting a SEND
        self.notify = {}                  # condvar -> latest NOTIFY step
        self.wakes = defaultdict(list)    # condvar -> WAKEs awaiting a NOTIFY
        self.spawns = defaultdict(list)   # child thread -> SPAWN steps
        self.arrivals = defaultdict(list)  # barrier round -> ARRIVE steps
        self.hub = {}                     # barrier round -> its hub
        self.departed = defaultdict(int)  # (barrier, thread) -> DEPARTs

    def resolve(self, name):
        """Lane label for a ``SPAWN``/``JOIN`` target (label or tid)."""
        if name in self.threads:
            return name
        return self.tid_label.get(name.removeprefix("tid-"), name)

    def drawn(self, step):
        """Record a drawn step; resolves spawns waiting on its thread."""
        thread = step.thread_id
        self.last[thread] = step
        if thread not in self.first:
            self.first[thread] = step
            for spawn in self.spawns.pop(thread, []):
                self.debugger.add_edge(spawn, step, "spawn", "spawn")

    def handle(self, verb, name, step):
        edge = self.debugger.add_edge
        channel = name.partition("#")[0]  # "jobs#7" -> arrow label "jobs"
        if verb == "SEND":
            if self.recvs[name]:
                edge(step, self.recvs[name].popleft(), "channel", channel)
            else:
                self.sends[name].append(step)
        elif verb == "RECV":
            if self.sends[name]:
                edge(self.sends[name].popleft(), step, "channel", channel)
            else:
                self.recvs[name].append(step)
        elif verb == "NOTIFY":
            self.notify[name] = step
            for wake in self.wakes.pop(name, []):
                if step.timestamp - wake.timestamp <= _WAKE_SKEW:
                    edge(step, wake, "condvar", name)
        elif verb == "WAKE":
            if name in self.notify:
                edge(self.notify[name], step, "condvar", name)
            else:
                self.wakes[name].append(step)
        elif verb == "SPAWN":
            child = self.resolve(name)
            if child in self.first:
                edge(step, self.first[child], "spawn", "spawn")
            else:
                self.spawns[child].append(step)
        elif verb == "JOIN":
            child = self.resolve(name)
            if child in self.last:
                edge(self.last[child], step, "join", "join")
        elif verb in ("ARRIVE", "DEPART"):
            barrier = channel  # "gate#3" -> hub label "gate"
            key = name
            if "#" not in name:  # untagged: round = this thread's departures + 1
                visit = (name, step.thread_id)
                key = f"{name}#{self.departed[visit] + 1}"
                if verb == "DEPART":
                    self.departed[visit] += 1
            if verb == "ARRIVE":
                arrivals = self.arrivals[key]
                # a thread arriving again in the same round: its earlier
                # arrival broke or timed out and never departed
                arrivals[:] = [a for a in arrivals if a.thread_id != step.thread_id]
                arrivals.append(step)
                return
            if key not in self.hub:
                arrivals = self.arrivals.pop(key, None) or [step]
                hub = self.debugger.add_sync_node(barrier, "barrier", arrivals)
                for arrival in arrivals:
                    if arrival is not step:
                        edge(arrival, hub, "barrier", None)
                self.hub[key] = hub
            edge(self.hub[key], step, "barrier", None)


def replay_trace(debugger, events, *, min_duration=0.0, max_depth=None,
                 label_fn=_short_name):
    """Feed ``events`` (from :func:`load_chrome_trace`) to ``debugger``.

    Construct the debugger with ``step_delay=0`` so the replay is instant.
    Events shorter than ``min_duration`` seconds or deeper than ``max_depth``
    are skipped. Events matching the lock-marker convention (``LOCK m``,
    ``RELEASE m``, ``BLOCKED m``) always replay, as lock operations; steps
    between an acquire and its release are drawn as holding the lock. A
    ``BLOCKED`` step gets a duration bar for the time spent waiting (its
    enclosing span's start to the marker), and when two threads' failed
    waits overlap while each held the lock the other wanted, a red
    ``DEADLOCK DETECTED`` node is drawn linking the two blocked steps.

    Happens-before markers (``SEND``/``RECV``, ``NOTIFY``/``WAKE``,
    ``SPAWN``/``JOIN``, ``ARRIVE``/``DEPART``; see the module docstring)
    also always replay, as steps linked across lanes by
    :meth:`VisualDebugger.add_edge` arrows.

    Variables: an event's ``vars`` (function arguments) become the step's
    ``state``, feeding the labels and the per-thread watch panel. ``counter``
    events draw no step; their values ride along on the thread's next drawn
    step. Returns the number of steps drawn.
    """
    held = defaultdict(set)      # thread -> mutex names currently held
    pending = defaultdict(dict)  # thread -> counter vars awaiting a step
    spans = defaultdict(list)    # thread -> open (start, end) enclosing spans
    holds = defaultdict(list)    # lock -> [thread, acquired_ts, released_ts|None]
    waits = []                   # (thread, lock, start, end, blocked step)
    hb = _HappensBefore(debugger, events)
    count = 0
    for ev in events:
        thread = ev["thread"]
        if ev.get("counter"):
            pending[thread].update(ev["vars"])
            continue

        stack = spans[thread]
        while stack and stack[-1][1] <= ev["ts"]:
            stack.pop()

        marker = _LOCK_MARKER.match(ev["name"])
        sync = _SYNC_MARKER.match(ev["name"])
        if not marker and not sync:
            # viztracer's own frames (e.g. log_instant) are profiler
            # plumbing, not user code — they must not count as the
            # enclosing span of a lock marker.
            if ev["dur"] > 0 and "viztracer" not in ev["name"]:
                stack.append((ev["ts"], ev["ts"] + ev["dur"]))
            if ev["dur"] < min_duration:
                continue
            if max_depth is not None and ev["depth"] > max_depth:
                continue

        state = {**pending.pop(thread, {}), **(ev.get("vars") or {})} or None
        if marker:
            verb, lock_name = marker.groups()
            wait_start = stack[-1][0] if stack else ev["ts"]
            waited = ev["ts"] - wait_start
            if verb == "LOCK":
                held[thread].add(lock_name)
                holds[lock_name].append([thread, ev["ts"], None])
            step = debugger.add_step(thread, ev["name"].lower(),
                                     timestamp=ev["ts"], depth=ev["depth"],
                                     duration=waited if verb == "BLOCKED" and waited > 0 else None,
                                     has_lock=bool(held[thread]),
                                     lock_acquired=verb == "LOCK",
                                     lock_released=verb == "RELEASE",
                                     lock_name=lock_name, state=state)
            if verb == "RELEASE":
                held[thread].discard(lock_name)
                for hold in reversed(holds[lock_name]):
                    if hold[0] == thread and hold[2] is None:
                        hold[2] = ev["ts"]
                        break
            if verb == "BLOCKED" or (verb == "LOCK" and waited >= _CONTENDED_WAIT):
                for o_thread, o_lock, o_start, o_end, o_step in waits:
                    overlap = (max(wait_start, o_start), min(ev["ts"], o_end))
                    if (o_thread != thread and overlap[0] <= overlap[1]
                            and _holder_during(holds[lock_name], *overlap) == o_thread
                            and _holder_during(holds[o_lock], *overlap) == thread):
                        _draw_deadlock(step, o_step)
                waits.append((thread, lock_name, wait_start, ev["ts"], step))
            hb.drawn(step)
        elif sync:
            verb, name = sync.groups()
            name = name.strip()
            if ev.get("ref_tid") is not None:  # exact thread, even if names repeat
                name = hb.tid_label.get(str(ev["ref_tid"]), name)
            label = verb.lower() + " " + (hb.resolve(name)
                                          if verb in ("SPAWN", "JOIN") else name)
            step = debugger.add_step(thread, label, timestamp=ev["ts"],
                                     depth=ev["depth"],
                                     has_lock=bool(held[thread]), state=state)
            hb.drawn(step)
            hb.handle(verb, name, step)
        else:
            step = debugger.add_step(thread, label_fn(ev["name"]),
                                     timestamp=ev["ts"], depth=ev["depth"],
                                     duration=ev["dur"],
                                     has_lock=bool(held[thread]), state=state)
            hb.drawn(step)
        count += 1
    return count
