"""Template-scoped geometry bounds for animation compiler skeleton inputs."""
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

from ..tags.backend import TagDocument
from .halo2_animation import render_sources
from .jms_format import JMS, JMSError
from .writers import write_jms


def manifest_path(source):
    return Path(str(source) + '.animation_bounds.json')


def source_manifest(asset, skeleton_only, *, maya_order=False):
    data = dict(version=1, skeleton_only=bool(skeleton_only))
    if skeleton_only:
        stream = StringIO()
        write_jms(asset, stream, maya_order=maya_order)
        data['sha256'] = sha256(stream.getvalue().encode('utf-8')).hexdigest()
    return json.dumps(data, indent=2) + '\n'


def _legacy_helper(source):
    """Recognize old empty skeletons and the exact pre-manifest default mesh."""
    if source.stat().st_size > 131072:
        return False
    try:
        asset = JMS.from_file(source)
    except (OSError, JMSError, ValueError):
        return False
    if not asset.nodes or asset.xrefs or asset.instances or asset.shapes:
        return False
    if not asset.vertices and not asset.triangles:
        return True
    # A known old Foundry default, not an arbitrary small render mesh. New
    # outputs carry an explicit, content-checked declaration instead.
    return (len(asset.materials) == 1 and asset.materials[0].name == 'collection invalid'
            and asset.materials[0].definition == 'default default'
            and len(asset.triangles) == 1 and asset.triangles[0].vertices == (0, 1, 2)
            and len(asset.vertices) == 3 and not asset.markers
            and all(vertex.position == position and not vertex.uvs
                    and vertex.influences == ((0, 1.0),)
                    and vertex.color == (1., 1., 1.)
                    and all(abs(n - .5773502692) < 1e-7 for n in vertex.normal)
                    for vertex, position in zip(asset.vertices,
                        ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.)))))


def skeleton_only_sources(asset_path):
    """Use disk inputs for Full and Tags Only, including mixed render sources."""
    directory = Path(asset_path, 'render')
    # Model exports can put real geometry in ASS beside a marker/skeleton JMS.
    # Never restore old geometry bounds over that model's new render input.
    if directory.is_dir() and any(p.is_file() and p.suffix.lower() == '.ass' for p in directory.iterdir()):
        return False
    sources = render_sources(asset_path)
    if not sources:
        return False
    for source in sources:
        manifest = manifest_path(source)
        if not manifest.is_file():
            if not _legacy_helper(source):
                return False
            continue
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        if (not isinstance(data, dict) or data.get('version') != 1
                or data.get('skeleton_only') is not True
                or data.get('sha256') != sha256(source.read_bytes()).hexdigest()):
            return False
    return True


def _rows(document):
    field = document.tag.root().field('additional node data')
    return () if field is None else field.as_block() or ()


def _bounds(row):
    return tuple(tuple(row.field(name).value.to_array()) for name in ('min bounds', 'max bounds'))


def _snapshot(path, tags_root, game):
    with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as document:
        return {str(row.field('node name').value): _bounds(row) for row in _rows(document)}


@dataclass
class TemplateNodeBounds:
    destination: Path
    tags_root: Path
    game: str
    existing: dict
    template: dict

    @classmethod
    def capture(cls, destination, template, tags_root, game, asset_path):
        if game not in {'halo3', 'halo3odst'} or not template:
            return None
        tags_root = Path(tags_root)
        template = tags_root / template
        if not template.is_file() or not skeleton_only_sources(asset_path):
            return None
        destination = Path(destination)
        existing = _snapshot(destination, tags_root, game) if destination.is_file() else {}
        return cls(destination, tags_root, game, existing, _snapshot(template, tags_root, game))

    def restore(self):
        changed = 0
        with TagDocument(self.destination, tags_root=self.tags_root,
                         game=self.game, must_exist=True) as document:
            for row in _rows(document):
                name = str(row.field('node name').value)
                bounds = self.existing.get(name, self.template.get(name))
                if bounds is None or bounds == _bounds(row):
                    continue
                for field, values in zip(('min bounds', 'max bounds'), bounds):
                    target = row.field(field)
                    target.set(type(target.value)(*values))
                document.tag_has_changes = True
                changed += 1
        return changed
