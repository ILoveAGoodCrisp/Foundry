"""Detached Reach seam topology and lighting probe data for the BSP workspace."""
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from math import dist, isfinite
from pathlib import Path, PureWindowsPath
import re

from .backend import TagDocument, group_names, read_only_tags
from .scenario import ScenarioDocument
from .scenario_ai import block, value as read_value
from ..scenario_object_identity import ObjectIdentifier
from .scenario_objects import bsp_references, object_identifier, read_identifier
from .seams import SeamGeometry, StructureSeamsDocument, read_seam, seam_identifier
from .scenario_volumes import fingerprint
from . import scenario_airprobes as airprobes, scenario_cubemaps as cubemaps


@dataclass(frozen=True)
class BspLink:
    index: int
    path: str
    clusters: tuple[int, ...]
    mapped_edges: int
    centers: tuple = ()
    checksum: int | None = None
    cluster_count: int = 0
    stamp: str = ''
    signature: tuple = ()


@dataclass(frozen=True)
class Seam:
    path: str
    local: bool
    geometry: SeamGeometry
    links: tuple[BspLink, ...]


@dataclass(frozen=True)
class Topology:
    seams: tuple[Seam, ...]
    notices: tuple[str, ...]
    inputs: tuple = ()


@dataclass(frozen=True)
class StructureDesign:
    shared: str
    local: str
    shared_exists: bool
    local_exists: bool
    shared_editable: bool
    local_editable: bool

    @property
    def label(self):
        return PureWindowsPath(self.shared or self.local).stem or 'Empty Slot'


def read_designs(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        designs = []
        project = Path(root).resolve()
        for row in doc.block(doc.tag.root(), 'structure designs'):
            shared = reference_path(doc.reference(row, 'structure design'))
            local = reference_path(doc.reference(row, 'local structure design'))
            shared_file = dependency_path(root, shared) if shared else None
            local_file = dependency_path(root, local) if local else None
            shared_exists = shared_file is not None and shared_file.is_file()
            local_exists = local_file is not None and local_file.is_file()
            designs.append(StructureDesign(shared, local, shared_exists, local_exists,
                                           shared_exists and shared_file.is_relative_to(project),
                                           local_exists and local_file.is_relative_to(project)))
        return tuple(designs)


def read_design_boundaries(relative, root):
    from . import structure_ceiling_edit
    path = dependency_path(root, relative)
    with read_only_tags(), TagDocument(path, tags_root=path.parent, game='reach', must_exist=True) as doc:
        return structure_ceiling_edit.read(doc)


@dataclass(frozen=True)
class Probes:
    bsps: tuple[str, ...]
    airprobes: tuple[airprobes.Point, ...]
    cubemaps: tuple[cubemaps.Point, ...]


def reach_open_edges(text):
    """Read named Reach Tool collision markers in game world units."""
    shapes = re.split(r'\bgeometry\s+DEF\s+"([^"\r\n]+)"\s+IndexedLineSet\b', text)
    edges = defaultdict(list)
    for title, shape in zip(shapes[1::2], shapes[2::2]):
        if not title.startswith('open edge: ') or not (name := title[len('open edge: '):].strip()):
            continue
        positions = re.search(r'\bpoint\s*\[([^]]*)\]', shape)
        indices = re.search(r'\bcoordIndex\s*\[([^]]*)\]', shape)
        if positions is None or indices is None:
            raise ValueError(f'Invalid collision diagnostic for {name}.')
        values = tuple(float(token) for token in positions[1].replace(',', ' ').split())
        if len(values) % 3 or not all(map(isfinite, values)):
            raise ValueError(f'Invalid collision coordinates for {name}.')
        vertices = tuple(tuple(value * .01 for value in values[i:i + 3]) for i in range(0, len(values), 3))
        path = []
        for index in (*map(int, indices[1].replace(',', ' ').split()), -1):
            if index == -1:
                edges[name].extend((vertices[a], vertices[b]) for a, b in zip(path, path[1:]))
                path.clear()
            elif 0 <= index < len(vertices):
                path.append(index)
            else:
                raise ValueError(f'Invalid collision edge index for {name}.')
    return tuple((name, tuple(lines)) for name, lines in edges.items() if lines)


def reach_open_edge_exports(output):
    """Read the exported mesh files named alongside Tool's collision errors."""
    sources = defaultdict(set)
    for name, meshes in re.findall(
            r'^\(structure_bsp [^:\r\n]+:poop (.+?)\)[ \t]+\d+ edges?: ([^\r\n]+)', output, re.MULTILINE):
        sources[name.casefold()].update(PureWindowsPath(filename).name.casefold() for filename in
                                        re.findall(r'\(file=(.+?\.gr2), material=', meshes, re.IGNORECASE))
    return sources


def reference_path(reference):
    return reference.RelativePathWithExtension.replace('\\', '/') if reference is not None else ''


def dependency_path(root, relative):
    parts = PureWindowsPath(relative)
    if parts.anchor or '..' in parts.parts:
        raise ValueError(f'Expected a tag-relative path for {relative}.')
    # The compiled dependency may be shared through a project junction.
    return Path(root).joinpath(*parts.parts).resolve()


def file_signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def read_probes(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return Probes(tuple(reference_path(ref) for ref in bsp_references(document)),
                      airprobes.read(document), cubemaps.read(document))


@dataclass(frozen=True)
class ProbePlacement:
    name: str
    origin: tuple | None
    lighting_group: str = ''


@dataclass(frozen=True)
class ObjectProbe:
    block: str
    index: int
    identifier: ObjectIdentifier | None
    placements: tuple[ProbePlacement, ...]
    samples: tuple
    bounds: tuple

    @property
    def placement(self):
        return self.placements[0] if len(self.placements) == 1 else None

    @property
    def label(self):
        kind = 'Machine' if self.block == 'machines' else 'Scenery'
        name = self.placement.name if self.placement else (
            f'ID {self.identifier.uid:08X}' if self.identifier else 'No object ID')
        return f'{kind} {self.index + 1} · {name}'


def read_object_probes(path, root, bsp):
    from .scenario_wetness import bound_lighting
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        _, _, _, lighting = bound_lighting(document, bsp)
        scenario = document.tag.root()
        names = [document.value(row, 'name') for row in block(scenario, 'object names')]
        result = []
        for family, placement_block, palette in (
                ('scenery probes', 'scenery', 'scenery palette'),
                ('device machine probes', 'machines', 'machine palette')):
            baked = block(lighting, family)
            if not len(baked):
                continue
            placements = defaultdict(list)
            definitions = [document.reference(row, 'name') for row in block(scenario, palette)]
            for i, row in enumerate(block(scenario, placement_block)):
                definition = document.value(row, 'type')
                identifier = object_identifier(row)
                if identifier is None or not 0 <= definition < len(definitions) or definitions[definition] is None:
                    continue
                slot = document.value(row, 'name')
                name = names[slot] if 0 <= slot < len(names) else ''
                if not name:
                    name = f'{PureWindowsPath(reference_path(definitions[definition])).stem}:{i}'
                owner = row.field('object data').as_struct()
                origin = tuple(owner.field('position').value.to_array())
                # Attached placements store local coordinates. The baked scenery row
                # has no world position of its own.
                if owner.field('parent id').as_struct().field('parent object').value >= 0 or not all(map(isfinite, origin)):
                    origin = None
                group = owner.field('light airprobe name').value or ''
                placements[identifier.key].append(ProbePlacement(name, origin, group))
            for i, row in enumerate(baked):
                identifier = read_identifier(row.field('object id'))
                matches = tuple(placements.get(identifier.key, ())) if identifier else ()
                samples, bounds = (), ()
                if placement_block == 'machines':
                    samples = tuple(tuple(point.field('position').value.to_array()) for point in block(row, 'probes'))
                    bounds = tuple(tuple(row.field(f'{axis}{end}').value for axis in 'xyz') for end in (0, 1))
                    if any(not all(map(isfinite, point)) for point in (*samples, *bounds)) or any(
                            lo > hi for lo, hi in zip(*bounds)):
                        raise ValueError(f'Machine probe {i + 1} has invalid baked coordinates.')
                result.append(ObjectProbe(placement_block, i, identifier, matches, samples, bounds))
        return tuple(result)


@dataclass(frozen=True)
class DependencyIssue:
    owner: str
    path: str
    detail: str
    position: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class StructureReport:
    checked: int
    issues: tuple[DependencyIssue, ...]


@dataclass(frozen=True)
class RequiredResourceReport(StructureReport):
    assets: tuple[str, ...]


# These fields distinguish the structures Reach actually consumes. File extensions,
# group versions and even structure identifiers can be identical between kits.
_REACH_STRUCTURE_FIELDS = {
    'sbsp': (('build identifier', 'struct'), ('environment object palette', 'block')),
    'sddt': (('render geometry/meshes', 'block'), ('physics/soft ceilings block', 'block')),
    'stse': (('structure manifest', 'struct'), ('seams', 'block')),
    'stli': (('generic light definitions', 'block'), ('generic light instances', 'block'),
             ('screen space light shader override', 'block'), ('regions', 'block')),
    'sLdT': (('lightmap BSP references', 'block'), ('airprobes', 'block')),
    'Lbsp': (('structure BSP import checksum', 'long integer'), ('faux sh3 texture reference', 'tag reference')),
    'wetn': (('wetness pervertrex texture reference', 'tag reference'), ('instance_offset', 'block')),
}


def _check_reach_structure_layout(tag):
    if tag.group_tag not in _REACH_STRUCTURE_FIELDS:
        return
    root = tag.root()
    # Older shipped Reach designs omit the per-instance texcoord buffer too.
    # The PCA mesh block identifies the later render layout without rejecting them.
    if tag.group_tag == 'sddt' and root.field_path('render geometry/PCA Mesh Indices') is not None:
        raise ValueError('This structure design uses a later render geometry layout with PCA mesh indices.')
    for path, kind in _REACH_STRUCTURE_FIELDS[tag.group_tag]:
        field = root.field_path(path)
        if field is None or field.type_name != kind:
            raise ValueError(f'The stored layout is incompatible with Reach. Expected {path} ({kind}).')


def _read_dependency(document, source, group):
    if not source.is_file():
        raise ValueError('The referenced tag is missing from the project.')
    tag = document.api.TagFile.read(source)
    if tag.group_tag != group:
        raise ValueError(f'The reference requires tag group {group}. The file contains {tag.group_tag}.')
    _check_reach_structure_layout(tag)
    return tag


def check_required_resources(document, relative):
    """Check the listed tags and any nested required-resource lists, once per file and group."""
    extensions = group_names(str(document.definitions / document.definitions_profile / '_meta.json'))
    pending = deque([('Required Resources', relative, 'sdzg')])
    issues = []
    assets = set()
    visited = {}
    checked = 0
    while pending:
        owner, relative, group = pending.popleft()
        if group != 'sdzg':
            assets.add(PureWindowsPath(relative).as_posix().casefold())
        checked += 1
        try:
            source = dependency_path(document.tags_root, relative)
            key = source, group
            if key in visited:
                if visited[key]:
                    issues.append(DependencyIssue(owner, relative, visited[key]))
                continue
            error = ''
            try:
                tag = _read_dependency(document, source, group)
                if group == 'sdzg':
                    field = tag.root().field('resources')
                    if field is None or field.type_name != 'block':
                        error = 'The tag has no Reach resources block.'
            except (OSError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
                error = str(exc)
            visited[key] = error
            if error:
                issues.append(DependencyIssue(owner, relative, error))
                continue
            if group != 'sdzg':
                continue
            for i, row in enumerate(field.as_block()):
                entry = row.field('reference')
                label = f'{relative} · Resource {i + 1}'
                if entry is None or entry.type_name != 'tag reference':
                    issues.append(DependencyIssue(label, relative, 'The row has no resource reference field.'))
                elif (value := entry.value) and value[1]:
                    kind = document.api.format_group_tag(value[0])
                    ext = extensions.get(kind)
                    if ext:
                        pending.append((label, f'{PureWindowsPath(value[1]).as_posix()}.{ext}', kind))
                    else:
                        issues.append(DependencyIssue(label, value[1], f'Unknown Reach tag group {kind}.'))
        except (OSError, TypeError, ValueError, RuntimeError, document.api.BlamTagsError) as exc:
            issues.append(DependencyIssue(owner, relative, str(exc)))
    return RequiredResourceReport(checked, tuple(issues), tuple(sorted(assets)))


def _check_structure_lights(root, path, label, issues, inspect):
    count = len(block(root, 'generic light definitions'))
    for index, light in enumerate(block(root, 'generic light instances')):
        first_issue = len(issues)
        owner = f'{label} · Light {index}'
        slot = read_value(light, 'definition index')
        if type(slot) is not int:
            issues.append(DependencyIssue(owner, path, 'The light has no Reach definition index.'))
        elif slot not in range(count):
            issues.append(DependencyIssue(owner, path, f'Light definition {slot} is outside the {count} stored definitions.'))
        for name, group in (('user control', 'ligh'), ('shader reference', 'rmdf'),
                            ('gel reference', 'bitm'), ('lens flare reference', 'lens')):
            inspect(light, name, group, f'{owner} · {name}', leaf=True)
        if len(issues) > first_issue:
            origin = light.field('origin')
            if origin is not None and origin.type_name == 'real point 3d':
                point = tuple(origin.value.to_array())
                if all(map(isfinite, point)):
                    issues[first_issue:] = [replace(issue, position=point) for issue in issues[first_issue:]]


def _check_saved_seams(document, root, path, label, issues):
    for index, row in enumerate(document.block(root, 'seams')):
        owner = f'{label} · Seam {index}'
        try:
            mesh = read_seam(document, index, row, topology=True)
            original = document.required_field(row, 'original').as_struct()
            for slot, vertex in enumerate(document.block(original, 'original vertices')):
                point = document.value(vertex, 'final point index')
                if point not in range(len(mesh.vertices)):
                    position = tuple(document.value(vertex, 'original vertex').to_array())
                    issues.append(DependencyIssue(owner, path,
                        f'Source vertex {slot} refers to final point {point}. The seam has {len(mesh.vertices)} points.',
                        position if all(map(isfinite, position)) else None))
                    break
            final = document.required_field(row, 'final').as_struct()
            plane_count = len(document.block(final, 'planes'))
            for slot, triangle in enumerate(document.block(final, 'triangles')):
                # Reach uses the high bit to reverse the orientation of a plane.
                plane = document.value(triangle, 'final plane') & 0x7fffffff
                if plane >= plane_count:
                    vertices = (mesh.vertices[i] for i in mesh.triangles[slot])
                    center = tuple(sum(axis) / 3 for axis in zip(*vertices))
                    issues.append(DependencyIssue(owner, path,
                        f'Triangle {slot} refers to final plane {plane}. The seam has {plane_count} planes.', center))
                    break
        except (ValueError, TypeError, RuntimeError, document.api.BlamTagsError) as exc:
            issues.append(DependencyIssue(owner, path, str(exc)))


def read_structure_report(path, root):
    """Inspect only saved references. Unlit BSPs need no lightmap row."""
    issues = []
    checked = 0
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as scenario:
        # Many light instances share a bitmap or lens flare. Retain only its diagnostic.
        leaf_errors = {}

        def inspect(row, field, group, label, *, required=False, leaf=False):
            nonlocal checked
            relative = ''
            try:
                if row.field(field) is None and not required:
                    return None
                ref = scenario.reference(row, field)
                if ref is None:
                    if required:
                        issues.append(DependencyIssue(label, '', 'The tag reference is empty.'))
                    return None
                checked += 1
                relative = reference_path(ref)
                declared = scenario.api.format_group_tag(row.field(field).value[0])
                if declared != group:
                    issues.append(DependencyIssue(label, relative, f'This field requires tag group {group}. The reference uses {declared}.'))
                    return None
                if leaf:
                    key = relative.casefold(), group
                    if key not in leaf_errors:
                        try:
                            _read_dependency(scenario, dependency_path(root, relative), group)
                            leaf_errors[key] = ''
                        except (OSError, ValueError, RuntimeError, scenario.api.BlamTagsError) as exc:
                            leaf_errors[key] = str(exc)
                    if leaf_errors[key]:
                        issues.append(DependencyIssue(label, relative, leaf_errors[key]))
                    return None
                return _read_dependency(scenario, dependency_path(root, relative), group).root()
            except (OSError, TypeError, ValueError, RuntimeError, scenario.api.BlamTagsError) as exc:
                issues.append(DependencyIssue(label, relative, str(exc)))
                return None

        top = scenario.tag.root()
        resources = top.field('required resources')
        if resources is not None and (ref := resources.value) and ref[1]:
            if scenario.api.format_group_tag(ref[0]) == 'sdzg':
                report = check_required_resources(scenario, reference_path(scenario.reference(top, 'required resources')))
                issues.extend(report.issues)
                checked += report.checked
            else:
                inspect(top, 'required resources', 'sdzg', 'Required Resources')
        bsps = scenario.block(top, 'structure bsps')
        point_count = len(block(top, 'cubemaps'))
        checksums = {}
        for index, row in enumerate(bsps):
            reflections = []
            for field, group in (('structure bsp', 'sbsp'), ('local structure bsp', 'sbsp'),
                                 ('structure lighting_info', 'stli'), ('local structure lighting_info', 'stli')):
                label = f'BSP {index} · {field}'
                item = inspect(row, field, group, label, required=field == 'structure bsp')
                if item is not None and group == 'stli':
                    source = reference_path(scenario.reference(row, field))
                    _check_structure_lights(item, source, label, issues, inspect)
                if item is not None and group == 'sbsp':
                    source = reference_path(scenario.reference(row, field))
                    for ci, cluster in enumerate(block(item, 'clusters')):
                        for ri, reflection in enumerate(block(cluster, 'cluster cubemaps')):
                            reflections.append((source, f'{label} · Cluster {ci} · Cubemap {ri}',
                                                read_value(reflection, 'scenario cubemap index'),
                                                read_value(reflection, 'cubemap bitmap index')))
                    checksum = item.field('import info checksum')
                    if checksum is not None:
                        checksums.setdefault(index, set()).add(checksum.value)
                    else:
                        issues.append(DependencyIssue(label, reference_path(scenario.reference(row, field)),
                                                      'The structure has no Reach import checksum.'))
            label = f'BSP {index} · Cubemaps'
            field = 'cubemap bitmap group reference'
            bitmap = inspect(row, field, 'bitm', label)
            image_count = None
            if bitmap is not None:
                relative = reference_path(scenario.reference(row, field))
                images = block(bitmap, 'bitmaps')
                image_count = len(images)
                if image_count == 0:
                    issues.append(DependencyIssue(label, relative, 'The bound cubemap bitmap has no images.'))
                for image_index, image in enumerate(images):
                    kind = read_value(image, 'type')
                    width, height = read_value(image, 'width'), read_value(image, 'height')
                    if kind != 'cube map' or width is None or width <= 0 or width != height:
                        issues.append(DependencyIssue(f'{label} · Image {image_index}', relative,
                                      f'Expected a square cube map. This image is {kind}, {width} × {height}.'))
            for source, owner, point, image in reflections:
                if point is not None and not -1 <= point < point_count:
                    issues.append(DependencyIssue(owner, source,
                                  f'Generated reflection uses scenario cubemap {point}. The scenario has {point_count} points.'))
                if image is not None and (image < -1 or image_count is not None and image >= image_count):
                    issues.append(DependencyIssue(owner, source, f'Generated reflection has invalid bitmap image index {image}.'))
                elif image is not None and image >= 0 and not read_value(row, field):
                    issues.append(DependencyIssue(owner, source, f'Generated reflection uses image {image} with no bound cubemap bitmap.'))
        for index, row in enumerate(scenario.block(top, 'structure designs')):
            for field in ('structure design', 'local structure design'):
                inspect(row, field, 'sddt', f'Design {index} · {field}', required=field == 'structure design')
        for field in ('structure seams', 'local structure seams'):
            label = field.title()
            seam = inspect(top, field, 'stse', label)
            if seam is not None:
                _check_saved_seams(scenario, seam, reference_path(scenario.reference(top, field)), label, issues)

        lightmap = inspect(top, 'new lightmaps', 'sLdT', 'Scenario lightmap')
        if lightmap is not None and lightmap.field('lightmap BSP references') is None:
            issues.append(DependencyIssue('Scenario lightmap', reference_path(scenario.reference(top, 'new lightmaps')),
                                          'The tag has no Reach lightmap BSP references block.'))
        elif lightmap is not None:
            seen = {}
            for index, row in enumerate(scenario.block(lightmap, 'lightmap BSP references')):
                label = f'Lightmap row {index}'
                field = 'lightmap bsp data reference'
                data = inspect(row, field, 'Lbsp', label, required=True)
                wetness = inspect(row, 'wetness bsp reference', 'wetn', f'{label} · Wetness')
                if wetness is not None:
                    wet_path = reference_path(scenario.reference(row, 'wetness bsp reference'))
                    atlas = 'wetness pervertrex texture reference'
                    # Uniformly sampled instances use the wetness byte table.
                    # Vertex ranges in either offset block require the atlas.
                    wet_label = f'{label} · Vertex wetness bitmap'
                    ref = read_value(wetness, atlas)
                    if (not ref or not ref[1]) and any(
                            read_value(r, 'cluster offset', -1) >= 0 and not read_value(r, 'single probe', False)
                            for name in ('cluster_offset', 'instance_offset') for r in block(wetness, name)):
                        issues.append(DependencyIssue(wet_label, wet_path,
                                      'The wetness tag has per-vertex sample ranges but no bitmap. Rebuild wetness for this BSP.'))
                    else:
                        inspect(wetness, atlas, 'bitm', wet_label)
                if data is None:
                    continue
                for texture in ('faux sh3 texture reference', 'light direction texture reference', 'light intensity texture reference'):
                    inspect(data, texture, 'bitm', f'{label} · {texture.removesuffix(" reference")}')
                relative = reference_path(scenario.reference(row, field))
                slot = read_value(data, 'bsp reference index')
                checksum = read_value(data, 'structure BSP import checksum')
                if slot is None or checksum is None:
                    issues.append(DependencyIssue(label, relative, 'The lighting data lacks a Reach BSP index or import checksum.'))
                    continue
                if slot not in range(len(bsps)):
                    issues.append(DependencyIssue(label, relative, f'The lighting data points to missing BSP slot {slot}.'))
                    continue
                if slot in seen:
                    issues.append(DependencyIssue(label, relative, f'Lightmap rows {seen[slot]} and {index} both target BSP {slot}.'))
                else:
                    seen[slot] = index
                if slot in checksums and checksum not in checksums[slot]:
                    issues.append(DependencyIssue(label, relative, f'The lighting checksum differs from the saved geometry for BSP {slot}.'))
                if wetness is not None:
                    wet_slot = read_value(wetness, 'bsp reference index')
                    wet_geometry = read_value(wetness, 'structure BSP import checksum')
                    if (wet_slot not in (-1, slot) or read_value(wetness, 'lightmap BSP import checksum') != checksum
                            or slot in checksums and wet_geometry not in checksums[slot]):
                        issues.append(DependencyIssue(f'{label} · Wetness', wet_path,
                                                      f'The wetness data does not match the saved lighting for BSP {slot}.'))
    return StructureReport(checked, tuple(issues))


def _collision_edges_match(document, geometry, mapping):
    """Reach can emit an edge mapping without a cluster or seam identifier."""
    interface = document.required_field(document.tag.root(), 'resource interface').as_struct()
    for resource in document.block(interface, 'raw_resources'):
        items = document.required_field(resource, 'raw_items').as_struct()
        for field, mask in (('collision bsp', 0xffff), ('large collision bsp', 0xffffffff)):
            for collision in document.block(items, field):
                edges = document.block(collision, 'edges')
                vertices = document.block(collision, 'vertices')
                for (first, second), index in zip(geometry.edges, mapping, strict=True):
                    if index == -1:
                        continue
                    if not 0 <= index < len(edges):
                        return False
                    edge = edges[index]
                    start = document.value(edge, 'start vertex') & mask
                    end = document.value(edge, 'end vertex') & mask
                    if max(start, end) >= len(vertices):
                        return False
                    a, b = (tuple(document.value(vertices[i], 'point').to_array()) for i in (start, end))
                    c, d = geometry.vertices[first], geometry.vertices[second]
                    # Independent collision and seam compiles round float32 endpoints.
                    tolerance = max(1., *(abs(v) for point in (c, d) for v in point)) * 2 ** -22
                    if not (max(dist(a, c), dist(b, d)) <= tolerance
                            or max(dist(a, d), dist(b, c)) <= tolerance):
                        return False
                return True
    return False


def bsp_links(document, bsp, path, candidates, *, ambiguous=()):
    root = document.tag.root()
    cluster_count = len(document.block(root, 'clusters'))
    checksum = read_value(root, 'import info checksum')
    unresolved = 0
    result = []
    for index, row in enumerate(document.block(root, 'seam identifiers')):
        edges = tuple(document.value(edge, 'structure edge index') for edge in document.block(row, 'edge mapping'))
        mapped = sum(edge >= 0 for edge in edges)
        clusters = {}
        for item in document.block(row, 'cluster mapping'):
            cluster = document.value(item, 'cluster_index')
            center = tuple(document.value(item, 'cluster center').to_array())
            clusters.setdefault(cluster, set()).add(center)
        if not mapped and not clusters:
            continue
        key = (index, seam_identifier(document, row, 'seams identifier'), len(edges))
        if not any(key[1]) and not clusters:
            # Match zero-ID rows by the authored slot and every mapped local edge.
            keys = [candidate for candidate in candidates if candidate[0] == index and candidate[2] == len(edges)]
            if (len(keys) == 1 and keys[0] not in ambiguous
                    and _collision_edges_match(document, candidates[keys[0]], edges)):
                key = keys[0]
        if key not in candidates or key in ambiguous or not all(0 <= cluster < cluster_count for cluster in clusters):
            unresolved += 1
            continue
        indices = tuple(sorted(clusters))
        centers = tuple((cluster, center) for cluster in indices if len(clusters[cluster]) == 1
                        for center in clusters[cluster] if all(map(isfinite, center)))
        result.append((key, BspLink(bsp, path, indices, mapped, centers, checksum, cluster_count)))
    return result, unresolved


def read_seams(path, root):
    notices = []
    inputs = []
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as scenario:
        tags = scenario.tag.root()
        sources, seen = [], set()
        for field in ('structure seams', 'local structure seams'):
            ref = scenario.reference(tags, field)
            relative = reference_path(ref)
            if not relative or relative.casefold() in seen:
                continue
            seen.add(relative.casefold())
            try:
                source = dependency_path(root, relative)
                if not source.is_file():
                    notices.append(f'Missing {field} tag · {relative}')
                    continue
                signature = file_signature(source)
                with StructureSeamsDocument(source, tags_root=source.parent, game='reach', must_exist=True) as document:
                    geometry = document.read_geometry(topology=True)
                if file_signature(source) != signature:
                    raise ValueError('The seam file changed while reading it.')
                inputs.append((relative, signature))
                sources.extend((relative, field.startswith('local'), item) for item in geometry)
            except (OSError, ValueError, RuntimeError, scenario.api.BlamTagsError) as exc:
                notices.append(f'Cannot read {field} · {exc}')
        # Reach can compile multiple pieces of one seam with the same ID.
        # Require the actual BSP mapping slot and compiled edge count too.
        candidates, ambiguous = {}, set()
        for _, _, item in sources:
            if not any(item.identifier):
                continue
            identity = (item.index, item.identifier, len(item.edges))
            if candidates.setdefault(identity, item) != item:
                ambiguous.add(identity)
        if ambiguous:
            notices.append(f'{len(ambiguous)} seam slot(s) differ between the main and local tags.')
        links = defaultdict(list)
        if candidates.keys() - ambiguous:
            for bsp, ref in enumerate(bsp_references(scenario)):
                if ref is None:
                    continue
                relative = reference_path(ref)
                try:
                    source = dependency_path(root, relative)
                    signature = file_signature(source)
                    with TagDocument(source, tags_root=source.parent, game='reach', must_exist=True) as document:
                        mappings, unresolved = bsp_links(document, bsp, relative, candidates, ambiguous=ambiguous)
                    stamp = fingerprint(source) if any(link.clusters for _, link in mappings) else ''
                    if file_signature(source) != signature:
                        raise ValueError('The BSP changed while reading its seam mappings.')
                except (OSError, ValueError, RuntimeError, scenario.api.BlamTagsError) as exc:
                    notices.append(f'Cannot inspect seams for {Path(relative).stem} · {exc}')
                    continue
                for key, link in mappings:
                    links[key].append(replace(link, stamp=stamp, signature=signature))
                if unresolved:
                    notices.append(f'{Path(relative).stem} has {unresolved} unmatched seam mapping(s).')
    records = tuple(Seam(source, local, item, tuple(links[item.index, item.identifier, len(item.edges)]))
                    for source, local, item in sources)
    return Topology(records, tuple(notices), tuple(inputs))
