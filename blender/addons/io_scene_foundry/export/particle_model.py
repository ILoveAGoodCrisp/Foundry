"""Seed explicit particle templates and restore bulk-model outputs on failure."""
from contextlib import contextmanager
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument


@contextmanager
def particle_model_template(destination, template, tags_root):
    destination = Path(destination)
    previous = destination.read_bytes() if destination.is_file() else None
    seed = None
    if previous is None and template:
        source = Path(tags_root, template)
        if source.suffix.lower() != destination.suffix.lower() or not source.is_file():
            raise ExportCancelled(f'{destination.suffix[1:].replace("_", " ").title()} template does not exist: {source}')
        # Validate before creating any output. A template only supplies the
        # initial tag; existing output settings remain authoritative.
        with TagDocument(source, tags_root=tags_root, game='halo2', must_exist=True):
            pass
        seed = source.read_bytes()
    try:
        if seed is not None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(seed)
        yield
    except BaseException:
        if previous is None:
            destination.unlink(missing_ok=True)
        else:
            destination.write_bytes(previous)
        raise
