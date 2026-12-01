"""Small CPU work budgets and rolling live-view measurements; no Blender data."""
from collections import defaultdict, deque
import math
import time

BACKGROUND_SECONDS = .002


class WorkBudget:
    """A soft deadline: an individual Blender operation cannot be interrupted."""
    def __init__(self, seconds=BACKGROUND_SECONDS, *, clock=None):
        self.clock = clock or time.perf_counter
        self.deadline = self.clock() + seconds
        self.used = 0

    def take(self):
        # Always make one unit of progress, even after a slow setup operation.
        if self.used and self.clock() >= self.deadline:
            return False
        self.used += 1
        return True

    def reserve(self, seconds):
        """Leave room for required work after a batch, such as graph evaluation."""
        self.deadline -= max(0, seconds)


class Monitor:
    """Bounded samples. Presentation means viewport submission, not scanout."""
    def __init__(self, capacity=240, *, clock=None):
        self.clock = clock or time.perf_counter
        self.costs = defaultdict(lambda: deque(maxlen=capacity))
        self.intervals = deque(maxlen=capacity)
        self.arrival_intervals = deque(maxlen=capacity)
        self.skipped = deque(maxlen=capacity)
        self.last_arrival = self.last_present = None
        self.received_serial = self.presented_serial = None
        self.received_at = None
        self.paused = False
        self.deferred = {}
        self._cached = None
        self._cached_at = -math.inf

    def record(self, stage, seconds):
        if math.isfinite(seconds) and seconds >= 0:
            self.costs[stage].append(seconds * 1000)

    def received(self, serial, now=None):
        now = self.clock() if now is None else now
        if serial == self.received_serial:
            return
        self.paused = False
        if self.last_arrival is not None:
            self.arrival_intervals.append((now - self.last_arrival) * 1000)
        self.last_arrival = self.received_at = now
        self.received_serial = serial

    def presented(self, serial, now=None):
        now = self.clock() if now is None else now
        if serial == self.presented_serial:
            return False
        if self.last_present is not None:
            self.intervals.append((now - self.last_present) * 1000)
            self.skipped.append(max(0, serial - self.presented_serial - 1))
        if serial == self.received_serial and self.received_at is not None:
            self.record('arrival_to_draw', now - self.received_at)
        self.last_present = now
        self.presented_serial = serial
        return True

    def pause(self):
        # Loading/undo gaps are not frames missed while viewing the game.
        if self.paused:
            return
        self.paused = True
        self.last_arrival = self.last_present = self.received_at = None
        self.received_serial = self.presented_serial = None
        self.intervals.clear()
        self.arrival_intervals.clear()
        self.skipped.clear()
        self._cached = None

    @staticmethod
    def stats(values):
        values = sorted(values)
        if not values:
            return {'samples': 0, 'mean_ms': 0., 'p95_ms': 0., 'max_ms': 0.}
        return {'samples': len(values), 'mean_ms': sum(values) / len(values),
                'p95_ms': values[math.ceil(len(values) * .95) - 1], 'max_ms': values[-1]}

    def snapshot(self, *, fresh=False):
        now = self.clock()
        if not fresh and self._cached is not None and now - self._cached_at < .5:
            return self._cached
        intervals = tuple(self.intervals)
        frame = self.stats(intervals)
        frame['fps'] = 1000 / frame['mean_ms'] if frame['mean_ms'] else 0.
        # Allow scheduling jitter; count intervals that miss a 60 Hz slot.
        frame['missed_60hz_slots'] = sum(max(0, math.floor(ms / (1000 / 60) + .5) - 1) for ms in intervals)
        frame['over_25ms'] = sum(ms > 25 for ms in intervals)
        frame['received_not_drawn'] = sum(self.skipped)
        self._cached = {'target_fps': 60, 'paused': self.paused, 'presentation': frame,
                        'capture_arrival': self.stats(self.arrival_intervals),
                        'cpu': {name: self.stats(values) for name, values in self.costs.items()},
                        'deferred': dict(self.deferred),
                        'note': 'Rolling viewport submissions and CPU wall times; not monitor scanout or GPU execution time. CPU stages overlap.'}
        self._cached_at = now
        return self._cached
