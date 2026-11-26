"""Queue authored wetness after strokes and Blender history changes."""
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .scenario import save_history, wetness, wetness_build


@dataclass(frozen=True)
class Request:
    bsps: tuple
    edits: tuple
    reads: dict


class Sampler:
    def __init__(self, controller):
        self.path = (controller.root / controller.source).resolve()
        self.root = Path(controller.root).resolve()
        self.bsps = set()
        self.reload_bsps = set()
        self.reload_all = False
        self.accepted = None
        self.restore()

    def restore(self):
        self.dirty, self.error, self.due = True, '', 0.

    def changed(self):
        self.dirty = True
        self.due = monotonic() + .12

    def tick(self, context):
        if not self.dirty or self.due > monotonic():
            return None
        self.dirty = False
        try:
            edits = wetness.live_edits(context.scene, self.path, self.root)
            self.bsps.update(edit.bsp for edit in edits)
            pending = wetness_build.affected(context.scene, self.path) | self.reload_bsps
            bsps = self.bsps - pending
            if bsps and not self.reload_all:
                reads = save_history.floor_reads(context.scene, self.path)
                if not wetness_build.restoring_lightmap(reads):
                    return Request(tuple(sorted(bsps)), edits, reads)
                edits = ()
            self.accepted = edits
        except (ReferenceError, RuntimeError, ValueError) as exc:
            self.error = str(exc)
        return None

    def acknowledge(self, request, error):
        if request is not None:
            self.error = error
            self.accepted = None if error else request.edits
