"""Template IK for new graph entries, with existing destination edits first."""
from dataclasses import dataclass
from pathlib import Path

from ..tags.backend import TagDocument


def _ik_blocks(document):
    content = document.required_field(document.tag.root(), 'content').as_struct()
    for mode in document.block(content, 'modes'):
        mode_name = str(document.value(mode, 'label'))
        yield (mode_name, None), document.block(mode, 'mode ik')
        for weapon in document.block(mode, 'weapon class'):
            yield (mode_name, str(document.value(weapon, 'label'))), document.block(weapon, 'weapon ik')


def _bindings(document, block):
    return tuple((str(document.value(row, 'marker')),
                  str(document.value(row, 'attach to marker'))) for row in block)


def _snapshot(path, tags_root, game):
    with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as document:
        return {key: _bindings(document, block) for key, block in _ik_blocks(document)}


@dataclass
class TemplateIk:
    destination: Path
    tags_root: Path
    game: str
    existing: dict
    template: dict

    @classmethod
    def capture(cls, destination, template, tags_root, game):
        """Read before compilation; an explicit, available template is required."""
        if game not in {'halo3', 'halo3odst'} or not template:
            return None
        tags_root = Path(tags_root)
        template = tags_root / template
        if not template.is_file():
            return None
        destination = Path(destination)
        existing = _snapshot(destination, tags_root, game) if destination.is_file() else {}
        return cls(destination, tags_root, game, existing, _snapshot(template, tags_root, game))

    def restore(self):
        """Only update entries present in the compiled graph; never recreate any."""
        changed = 0
        with TagDocument(self.destination, tags_root=self.tags_root,
                         game=self.game, must_exist=True) as document:
            for key, block in _ik_blocks(document):
                # An existing empty block is also an intentional destination edit.
                bindings = self.existing.get(key, self.template.get(key))
                if bindings is None or bindings == _bindings(document, block):
                    continue
                block.clear()
                for marker, target in bindings:
                    row = block[block.add()]
                    document.required_field(row, 'marker').set(marker)
                    document.required_field(row, 'attach to marker').set(target)
                document.tag_has_changes = True
                changed += 1
        return changed
