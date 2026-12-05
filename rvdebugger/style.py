"""Colors and heights used to render steps and lock operations.

Colors are RGB triples in the 0-255 range. The tables cover ``mutex1``..
``mutex4``; other lock names map deterministically onto a fallback palette.
"""

import zlib

from .model import StepNode

# Z height of each mutex's lock pins, stacked so multiple locks stay readable.
MUTEX_HEIGHTS = {"mutex1": 2.0, "mutex2": 2.2, "mutex3": 2.4, "mutex4": 2.6}

# (acquire_color, release_color) for the lock pin of each mutex.
PIN_COLORS = {
    "mutex1": ([255, 0, 0], [0, 255, 0]),       # red / green
    "mutex2": ([255, 165, 0], [0, 0, 255]),     # orange / blue
    "mutex3": ([128, 0, 128], [255, 192, 203]),  # purple / pink
    "mutex4": ([0, 128, 128], [255, 255, 0]),   # teal / yellow
}

# Color of the mutex node box and its acquire->release span for each mutex.
MUTEX_COLORS = {
    "mutex1": [255, 0, 255],   # magenta
    "mutex2": [0, 255, 255],   # cyan
    "mutex3": [255, 255, 0],   # yellow
    "mutex4": [0, 255, 0],     # green
}

_FALLBACK_HEIGHTS = (2.0, 2.2, 2.4, 2.6, 2.8, 3.0)
_FALLBACK_PIN_COLORS = (
    ([255, 0, 0], [0, 255, 0]),
    ([255, 165, 0], [0, 0, 255]),
    ([128, 0, 128], [255, 192, 203]),
    ([0, 128, 128], [255, 255, 0]),
    ([220, 20, 60], [64, 224, 208]),
    ([255, 105, 180], [154, 205, 50]),
)
_FALLBACK_MUTEX_COLORS = (
    [255, 0, 255],
    [0, 255, 255],
    [255, 255, 0],
    [0, 255, 0],
    [255, 140, 0],
    [138, 43, 226],
)


def _fallback_index(lock_name, size):
    return zlib.crc32(str(lock_name).encode("utf-8")) % size


def mutex_height(lock_name):
    """Z height of ``lock_name``'s pins."""
    if lock_name in MUTEX_HEIGHTS:
        return MUTEX_HEIGHTS[lock_name]
    return _FALLBACK_HEIGHTS[_fallback_index(lock_name, len(_FALLBACK_HEIGHTS))]


def pin_color(lock_name, is_acquire):
    """Pin color for an acquire (``is_acquire=True``) or release."""
    if lock_name in PIN_COLORS:
        acquire, release = PIN_COLORS[lock_name]
    else:
        acquire, release = _FALLBACK_PIN_COLORS[
            _fallback_index(lock_name, len(_FALLBACK_PIN_COLORS))
        ]
    return acquire if is_acquire else release


def mutex_color(lock_name):
    """Color of ``lock_name``'s mutex node and connection span."""
    if lock_name in MUTEX_COLORS:
        return MUTEX_COLORS[lock_name]
    return _FALLBACK_MUTEX_COLORS[
        _fallback_index(lock_name, len(_FALLBACK_MUTEX_COLORS))
    ]


def default_step_color(step: StepNode):
    """Green for normal steps, orange while a lock is held."""
    return [255, 165, 0] if step.has_lock else [0, 255, 0]
