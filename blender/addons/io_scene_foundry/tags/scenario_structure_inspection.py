"""Detached Reach seam topology and lighting probe data for the BSP workspace."""
from collections import defaultdict
from dataclasses import dataclass
from math import dist, isfinite
from pathlib import Path, PureWindowsPath
import re

from .backend import TagDocument, read_only_tags
from .scenario import ScenarioDocument
from .scenario_objects import bsp_references
from .seams import SeamGeometry, StructureSeamsDocument, seam_identifier
from . import scenario_airprobes as airprobes, scenario_cubemaps as cubemaps


@dataclass(frozen=True)
class BspLink:
    index: int
    path: str
    clusters: tuple[int, ...]
    mapped_edges: int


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


def read_probes(path, root):
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return Probes(tuple(reference_path(ref) for ref in bsp_references(document)),
                      airprobes.read(document), cubemaps.read(document))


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
    unresolved = 0
    result = []
    for index, row in enumerate(document.block(root, 'seam identifiers')):
        edges = tuple(document.value(edge, 'structure edge index') for edge in document.block(row, 'edge mapping'))
        mapped = sum(edge >= 0 for edge in edges)
        clusters = {document.value(item, 'cluster_index') for item in document.block(row, 'cluster mapping')}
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
        result.append((key, BspLink(bsp, path, tuple(sorted(clusters)), mapped)))
    return result, unresolved


def read_seams(path, root):
    notices = []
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
                with StructureSeamsDocument(source, tags_root=source.parent, game='reach', must_exist=True) as document:
                    sources.extend((relative, field.startswith('local'), item) for item in document.read_geometry(topology=True))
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
                    with TagDocument(source, tags_root=source.parent, game='reach', must_exist=True) as document:
                        mappings, unresolved = bsp_links(document, bsp, relative, candidates, ambiguous=ambiguous)
                except (OSError, ValueError, RuntimeError, scenario.api.BlamTagsError) as exc:
                    notices.append(f'Cannot inspect seams for {Path(relative).stem} · {exc}')
                    continue
                for key, link in mappings:
                    links[key].append(link)
                if unresolved:
                    notices.append(f'{Path(relative).stem} has {unresolved} unmatched seam mapping(s).')
    records = tuple(Seam(source, local, item, tuple(links[item.index, item.identifier, len(item.edges)]))
                    for source, local, item in sources)
    return Topology(records, tuple(notices))
