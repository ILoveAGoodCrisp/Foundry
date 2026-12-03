"""Sample the performance inspector only when its authoring state changes."""
import time

from .scenario import performances


class Sampler:
    def __init__(self, controller):
        self.controller = controller
        root = controller.root
        self.identity = str((root / controller.source).resolve()), str(root.resolve())
        self.original = None
        self.playback_status = ''
        self.restore()

    def restore(self):
        self.dirty, self.error, self.sent = True, '', None
        self.retry_at = 0.

    def tick(self, context):
        now = time.monotonic()
        deferred = any(message in self.error for message in ('Finish the running instance', 'Finish the running performances',
                       'Wait for the running performance to leave',
                       'point set is missing', 'point is missing', 'unresolved point',
                       'objective is missing', 'task is missing', 'unresolved objective',
                       'scenery action’s named placement is missing'))
        retry = deferred and now >= self.retry_at
        if not self.dirty and not retry:
            return None
        self.dirty = False
        sample = performances.preview_for(context.scene, self.identity)
        if sample is not None and self.original is None:
            self.original = performances.tags.Preview(sample.before, sample.before)
        sample = sample or self.original
        if sample != self.sent or retry:
            self.sent = sample
            self.retry_at = now + 2.
            return sample
