"""Stage verified Reach reflection bitmaps and their scenario BSP bindings."""
from base64 import b64decode, b64encode
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
import re
import zlib

from . import scenario_airprobe_build as lighting, scenario_cubemaps as cubemaps, scenario_wetness as tags
from . import scenario_zone_sets as zones
from .scenario_resources import _fingerprint
from .scenario_save_history import current, disk_revision, revision
from .scenario_wetness_build import assign, content_revision
from .scenario_zone_build import dependencies, stamp


BITMAP = '.bitmap'
BINDING = 'cubemap bitmap group reference'
BITMAP_GROUP = 0x6269746d
FACE = re.compile(r'cubemap_(\d+)_(\d+)_(\d+)_([0-5])\.dds', re.IGNORECASE)
RESULT = re.compile(r'Successfully generated bsp_(\d+) bmp_(\d+)\s*<-\s*cubemap_(\d+)')


@dataclass(frozen=True)
class Bitmap:
    bsp: int
    source: str
    destination: str
    points: tuple[int, ...]
    data: str


@dataclass(frozen=True)
class Build:
    points: tuple[cubemaps.Point, ...]
    inputs: tuple[str, ...]
    checks: tuple[tuple[Path, str | None], ...]
    bitmaps: tuple[Bitmap, ...] = ()
    missing: tuple[int, ...] = ()
    scope: tuple[int, ...] = ()


def inputs(document):
    top = document.tag.root()
    fields = ('zone sets', 'new lightmaps', 'cluster data', 'atmosphere', 'weather palette')
    return (lighting.lighting_revision(document), *(_fingerprint(top.field(name)).hex() for name in fields))


def prepare(document, edit, scope=(), zone_edit=None):
    points = cubemaps.stage(document, edit) if edit is not None else cubemaps.read(document)
    if not points:
        raise ValueError('Add a cubemap point before generating reflections.')
    root = document.tags_root
    bsps = cubemaps.bsp_keys(document)
    if any(not 0 <= i < len(bsps) or not bsps[i] for i in scope):
        raise ValueError('A BSP in the selected cubemap scope does not have a structure tag.')
    zones.stage(document, zone_edit, defer_sources=True)
    top = document.tag.root()
    checks = {(root / name).resolve(): value for name, value in dependencies(document)}
    names = set()
    lightmap = tags.reference(document, top, 'new lightmaps', '.scenario_lightmap')
    if lightmap:
        names.add(lightmap)
    if lightmap and tags.exists(root / lightmap):
        lm = tags.open_root(document, lightmap)
        for entry in tags.block(lm, 'lightmap BSP references'):
            name = tags.reference(document, entry, 'lightmap bsp data reference', '.scenario_lightmap_bsp_data')
            if name and tags.exists(root / name):
                bsp, revision = tags.bound_tag(document, name)
                checks[(root / name).resolve()] = revision
                names.update(texture for field in ('light direction texture reference', 'light intensity texture reference')
                             if (texture := tags.reference(document, bsp.root(), field, BITMAP)))
            elif name:
                names.add(name)
            wetness = tags.reference(document, entry, 'wetness bsp reference', '.scenario_wetness_bsp_data')
            if wetness:
                names.add(wetness)
                if tags.exists(root / wetness):
                    wetness_root = tags.open_root(document, wetness)
                    texture = tags.reference(document, wetness_root, 'wetness pervertrex texture reference', BITMAP)
                    if texture:
                        names.add(texture)
    names.update(name for entry in tags.block(top, 'structure bsps')
                 if (name := tags.reference(document, entry, BINDING, BITMAP)))
    names.update(ref.RelativePathWithExtension for entry in tags.block(top, 'skies')
                 if (ref := document.reference(entry, 'sky')))
    for name in names:
        path = (root / name).resolve()
        if path not in checks:
            checks[path] = content_revision(path)
    history = current()
    if history is not None:
        for path in checks.keys() & history.reads.keys():
            if stamp(path, disk_only=True) != checks[path]:
                raise ValueError(f'Save the restored {path.name} before generating reflections.')
    checks[document.system_path] = content_revision(document.system_path)
    return Build(points, inputs(document), tuple(sorted(checks.items())), scope=scope)


def verify(build):
    for path, expected in build.checks:
        if content_revision(path) != expected:
            raise ValueError(f'{path.name} changed since cubemap generation. Generate Cubemaps again.')


def source_manifest(directory, sources, count, valid_bsps):
    groups = defaultdict(set)
    for path in sources:
        relative = path.relative_to(directory)
        if path.resolve() != path or len(relative.parts) != 2:
            raise ValueError('Reach produced an unexpected cubemap source path.')
        bsp_match = re.fullmatch(r'bsp(\d+)', relative.parts[0], re.IGNORECASE)
        face_match = FACE.fullmatch(path.name)
        if bsp_match is None or face_match is None:
            raise ValueError(f'Unexpected Reach cubemap source {path.name}.')
        bsp = int(bsp_match[1])
        index, lighting_index, sample, face = map(int, face_match.groups())
        if bsp not in valid_bsps or not 0 <= index < count:
            raise ValueError('Reach captured a cubemap outside the staged scenario.')
        groups[bsp, index, lighting_index, sample].add(face)
    if any(faces != set(range(6)) for faces in groups.values()):
        raise ValueError('A cubemap capture is missing faces. Generate Cubemaps again.')
    manifest = defaultdict(set)
    for bsp, index, _, _ in groups:
        manifest[bsp].add(index)
    if not manifest:
        raise ValueError('TagTest did not capture reflections for this scenario.')
    return manifest


def scratch_bindings(document, relative):
    paths = {}
    for i, row in enumerate(tags.block(document.tag.root(), 'structure bsps')):
        if not tags.reference(document, row, 'structure bsp', '.scenario_structure_bsp'):
            continue
        name = relative / f'bsp_{i:03}.bitmap'
        assign(row.field(BINDING), name, BITMAP_GROUP)
        paths[i] = name
    return paths


def collect(document, plan, temporary, manifest, output):
    root, path = document.tags_root, document.system_path
    rows = tags.block(document.tag.root(), 'structure bsps')
    bindings = tuple(tags.reference(document, row, BINDING, BITMAP) for row in rows)
    uses = Counter(map(tags.key, bindings))
    order = defaultdict(dict)
    for bsp, image, point in RESULT.findall(output):
        bsp, image, point = int(bsp), int(image), int(point)
        if point not in manifest.get(bsp, ()) or image in order[bsp]:
            raise ValueError('Tool returned an unexpected cubemap-to-bitmap assignment.')
        order[bsp][image] = point
    checks = dict(plan.checks)
    bitmaps = []
    for bsp, indices in sorted(manifest.items()):
        expected = order[bsp]
        if set(expected) != set(range(len(indices))) or set(expected.values()) != indices:
            raise ValueError(f'Tool did not compile every captured cubemap for BSP {bsp}.')
        private = root / temporary[bsp]
        if private.resolve() != private or not private.is_file():
            raise ValueError(f'Tool did not write a private cubemap bitmap for BSP {bsp}.')
        bitmap = document.api.TagFile.read(private)
        images = tags.block(bitmap.root(), 'bitmaps')
        if bitmap.group_tag != 'bitm' or len(images) != len(expected):
            raise ValueError(f'Tool generated an unexpected bitmap for BSP {bsp}.')
        baked = tuple(expected[i] for i in range(len(images)))
        if len({cubemaps.registration_point(plan.points[i].position) for i in baked}) != len(baked):
            raise ValueError(f'Separate the cubemap points on BSP {bsp} so their reflection positions have distinct checksums.')
        for row, index in zip(images, baked, strict=True):
            point = plan.points[index]
            size = int(cubemaps.RESOLUTIONS[point.resolution])
            if (row.field('type').value != 'cube map' or row.field('width').value != size or row.field('height').value != size):
                raise ValueError(f'Tool generated an unexpected image size or type for cubemap {index}.')
            field = row.field('registration point')
            field.set(type(field.value)(*cubemaps.registration_point(point.position)))
        original = bindings[bsp]
        reusable = original if uses[tags.key(original)] == 1 else ''
        destination = lighting.reserve(root, path.parent.relative_to(root), checks, reusable,
                                       f'{path.stem}_bsp_{bsp:03}_reflections', BITMAP)
        data = b64encode(zlib.compress(bitmap.write_to_bytes())).decode('ascii')
        bitmaps.append(Bitmap(bsp, original, destination, baked, data))
    result = replace(plan, checks=tuple(checks.items()), bitmaps=tuple(bitmaps))
    verify(result)
    return result


def stage(document, plan):
    if plan is None:
        return ()
    verify(plan)
    if cubemaps.read(document) != plan.points or inputs(document) != plan.inputs:
        raise ValueError('Cubemap capture inputs changed. Discard the capture, save the input edits, and generate again.')
    rows = tags.block(document.tag.root(), 'structure bsps')
    bindings = tuple(tags.reference(document, row, BINDING, BITMAP) for row in rows)
    checks = dict(plan.checks)
    outputs = []
    for image in plan.bitmaps:
        if plan.scope and image.bsp not in plan.scope:
            raise ValueError('A cubemap bitmap is outside the staged BSP scope. Generate Cubemaps again.')
        row = rows[image.bsp]
        if bindings[image.bsp] != image.source:
            raise ValueError('A cubemap bitmap binding changed. Generate Cubemaps again.')
        if any(i != image.bsp and tags.key(name) == tags.key(image.destination) for i, name in enumerate(bindings)):
            raise ValueError('A staged cubemap bitmap is used by another BSP. Generate Cubemaps again.')
        path = document.tags_root / image.destination
        if path.parent != document.system_path.parent or path.resolve() != path or path not in checks or path.suffix != BITMAP:
            raise ValueError('A staged cubemap output is outside the scenario folder.')
        data = zlib.decompress(b64decode(image.data, validate=True))
        outputs.append(tags.Update(path, data, checks[path]))
        assign(row.field(BINDING), image.destination, BITMAP_GROUP)
    return tuple(outputs)


def restoring(reads, root):
    return any(path.suffix == BITMAP and '_reflections' in path.stem and path.is_relative_to(root)
               and disk_revision(path) != revision(data) for path, data in reads.items())
