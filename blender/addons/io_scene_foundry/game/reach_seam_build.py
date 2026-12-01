"""Run the Reach seam compiler against a private copy of a scenario sidecar."""
from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
import re
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from ..tags import scenario_cluster_reconcile as clusters, scenario_clusters, structure_proxy_decals
from ..tags.backend import TagDocument, read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_objects import bsp_references
from ..tags.scenario_structure_inspection import (
    Seam, Topology, bsp_links, dependency_path, reach_open_edges, reach_open_edge_exports, read_seams, reference_path,
)
from ..tags.scenario_zone_build import stamp
from ..tags.seams import StructureSeamsDocument
if TYPE_CHECKING:
    from .sapien_structure_review import DecalReview


@dataclass(frozen=True)
class BspComparison:
    index: int
    path: str
    cluster_count: tuple[int, int]
    instance_count: tuple[int, int]
    checksum_changed: bool
    cluster_sources: tuple[int, ...] | None
    unmatched_seams: int = 0


@dataclass(frozen=True)
class OpenCollisionEdges:
    bsp: str
    name: str
    lines: tuple[tuple[tuple[float, float, float], tuple[float, float, float]], ...]
    exports: tuple[str, ...] = ()


@dataclass(frozen=True)
class Review:
    topology: Topology
    saved_count: int
    compatible: bool
    bsps: tuple[BspComparison, ...] = ()
    decal_review: DecalReview | None = None
    open_edges: tuple[OpenCollisionEdges, ...] = ()


def collision_diagnostics(bsp, report, output, intermediates):
    sources = reach_open_edge_exports(output)
    for receiver, lines in reach_open_edges(report):
        filenames = sources.get(receiver.casefold(), ())
        exports = tuple(path.as_posix() for path in intermediates if path.name.casefold() in filenames)
        yield OpenCollisionEdges(bsp, receiver, lines, exports)


def bsp_compile_failure(bsp, output):
    limit = re.search(r'you have (\d+) instanced geometry definitions\. the limit is (\d+)', output, re.IGNORECASE)
    if limit:
        count, maximum = (int(value) for value in limit.groups())
        return f'{bsp} has {count:,} instanced geometry definitions. Reach supports up to {maximum:,} in one BSP.'
    return f'Reach Tool did not finish compiling {bsp}. See Foundry Output.'


def data_path(text, label):
    path = PureWindowsPath(text.strip())
    if (path.anchor or not path.parts or path.is_reserved()
            or any(part in {'.', '..'} or part.endswith(('.', ' ')) or ':' in part for part in path.parts)):
        raise ValueError(f'{label} must be relative to the project data folder.')
    return Path(*path.parts)


def project_file(data, path):
    source = (data / path).resolve()
    if not source.is_relative_to(data) or not source.is_file():
        raise ValueError(f'Missing project data file {path}.')
    return source


def prepare_sidecar(source, data, bsps):
    """Admit only the scenario's BSP records and their explicit GR2 inputs."""
    try:
        original = ET.parse(source).getroot()
    except ET.ParseError as exc:
        raise ValueError(f'Cannot read the Reach sidecar. {exc}') from exc
    asset = original.find('Asset')
    if asset is None or asset.get('Type') != 'scenario' or not asset.get('Name'):
        raise ValueError('Select a Reach scenario sidecar.')
    name = asset.get('Name')
    if data_path(name, 'Scenario name').name != name or '.' in name:
        raise ValueError('The sidecar has an invalid scenario name.')
    metadata = ET.Element('Metadata')
    if (header := original.find('Header')) is not None:
        metadata.append(header)
    scratch = Path('levels', 'foundry_seams')
    scenarios = ET.SubElement(metadata, 'Asset', {'Name': name, 'Type': 'scenario'})
    outputs = ET.SubElement(scenarios, 'OutputTagCollection')
    for kind, leaf in (('scenario', name), ('structure_seams', name), ('scenario_lightmap', name + '_faux_lightmap')):
        ET.SubElement(outputs, 'OutputTag', {'Type': kind}).text = str(scratch / leaf)
    if (faces := original.find('FaceCollections')) is not None:
        metadata.append(faces)
    contents = ET.SubElement(metadata, 'Contents')
    inputs = {}
    covered = set()
    for obj in original.findall('./Contents/Content[@Type="bsp"]/ContentObject[@Type="scenario_structure_bsp"]'):
        bsp_outputs = obj.findall('./OutputTagCollection/OutputTag[@Type="scenario_structure_bsp"]')
        if len(bsp_outputs) != 1:
            raise ValueError('Each Reach BSP record needs one structure tag output.')
        leaf = data_path(bsp_outputs[0].text or '', 'BSP output').name
        bsp = leaf.casefold()
        if bsp not in bsps:
            raise ValueError(f'{leaf} is outside the loaded scenario BSP set.')
        if bsp in covered:
            raise ValueError(f'The sidecar lists {leaf} more than once.')
        covered.add(bsp)
        content = ET.SubElement(contents, 'Content', {'Name': leaf, 'Type': 'bsp'})
        target = ET.SubElement(content, 'ContentObject', {'Name': '', 'Type': 'scenario_structure_bsp'})
        networks = obj.findall('ContentNetwork')
        if not networks:
            raise ValueError(f'{leaf} has no exported geometry.')
        for network in networks:
            relative = data_path(network.findtext('IntermediateFile', ''), 'BSP intermediate')
            if relative.suffix.casefold() != '.gr2':
                raise ValueError(f'{relative} is not a Reach GR2 intermediate.')
            inputs[relative] = project_file(data, relative)
            staged = ET.SubElement(target, 'ContentNetwork', network.attrib)
            ET.SubElement(staged, 'InputFile').text = str(relative.with_suffix('.blend'))
            ET.SubElement(staged, 'IntermediateFile').text = str(relative)
        bsp_files = ET.SubElement(target, 'OutputTagCollection')
        for kind in ('scenario_structure_bsp', 'scenario_structure_lighting_info'):
            ET.SubElement(bsp_files, 'OutputTag', {'Type': kind}).text = str(scratch / leaf)
    if missing := bsps - covered:
        raise ValueError('Export intermediates for every scenario BSP before compiling seams. Missing ' + ', '.join(sorted(missing)) + '.')
    return ET.ElementTree(metadata), inputs, scratch / name


def review_bsps(scenario, refs, generated, geometry, check):
    """Use the authored scenario's BSP indices for every candidate mapping."""
    root = scenario.tags_root
    candidate_slots = {(row.index, row.identifier, len(row.edges)): row for row in geometry if any(row.identifier)}
    assignments = scenario_clusters.indexed_rows(scenario, scenario_clusters.MAIN)
    links, comparisons, notices = {}, [], []
    for index, ref in enumerate(refs):
        check()
        source = dependency_path(root, ref)
        candidate = generated.parent / Path(ref).name
        with (TagDocument(source, tags_root=source.parent, game='reach', must_exist=True) as previous,
              TagDocument(candidate, tags_root=generated.parent, game='reach', must_exist=True) as rebuilt):
            old, new = clusters.geometry(previous), clusters.geometry(rebuilt)
            counts = tuple(len(doc.block(doc.tag.root(), 'instanced geometry instances')) for doc in (previous, rebuilt))
            sources = None
            if row := assignments.get(scenario_clusters.key(ref)):
                old_centroids = [scenario.value(point, 'centroid').to_array()
                                 for point in scenario_clusters.block(row, 'cluster centroids')]
                if scenario.value(row, 'bsp checksum') == new['checksum'] and len(old_centroids) == len(new['centroids']):
                    sources = tuple(range(len(old_centroids)))
                else:
                    sources = tuple(clusters.mapping(old_centroids, new['centroids']))
            matches, unresolved = bsp_links(rebuilt, index, ref, candidate_slots)
            for key, link in matches:
                links.setdefault(key, []).append(link)
            if unresolved:
                notices.append(f'{source.stem} has {unresolved} unmatched seam mapping(s).')
            comparisons.append(BspComparison(index, ref, (len(old['centroids']), len(new['centroids'])),
                                             counts, new['checksum'] != old['checksum'], sources, unresolved))
    return tuple(comparisons), tuple(notices), links


def build(project, source, scenario_path, root, run, cancelled, progress, *, data=None, build_bsps=False,
          allow_proxy_decals=False, verify=None):
    def check():
        if cancelled.is_set():
            raise CancelledError('Seam compilation cancelled.')

    check()
    data = Path(data or project / 'data').resolve()
    source = project_file(data, source)
    changes = {scenario_path: stamp(scenario_path), source: stamp(source)}
    with read_only_tags(), ScenarioDocument(scenario_path, tags_root=root, game='reach', must_exist=True) as scenario:
        refs = tuple(reference_path(ref) for ref in bsp_references(scenario))
        bsp_names = tuple(Path(ref).stem for ref in refs if ref)
        bsps = {name.casefold() for name in bsp_names}
        if not bsps or len(bsps) != len(refs):
            raise ValueError('The scenario needs uniquely named structure BSP references.')
        top = scenario.tag.root()
        saved_ref = reference_path(scenario.reference(top, 'structure seams'))
        local_ref = reference_path(scenario.reference(top, 'local structure seams'))
        split_refs = ()
        if verify is not None:
            from ..tags.scenario_resources import _references
            split_refs = tuple(reference_path(ref) for ref, _ in _references(scenario, existing_only=False))
    for ref in (*refs, saved_ref, local_ref, *split_refs):
        if ref:
            path = dependency_path(root, ref)
            changes[path] = stamp(path)
    xml, inputs, name = prepare_sidecar(source, data, bsps)
    bsp_exports = {item.get('Name').casefold(): tuple(Path(*PureWindowsPath(file.text).parts) for file in
                                                    item.findall('.//IntermediateFile'))
                   for item in xml.findall('./Contents/Content')}
    progress('Copying the BSP inputs to the isolated build…')
    with TemporaryDirectory(prefix='foundry_seams_', dir=project) as directory:
        working = Path(directory)
        (working / 'tags').mkdir()
        copyfile(project / 'project.root', working / 'project.root')
        for relative, filename in inputs.items():
            check()
            changes[filename] = stamp(filename)
            destination = working / 'data' / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            copyfile(filename, destination)
            if stamp(destination) != changes[filename]:
                raise ValueError(f'{filename.name} changed while copying the geometry. Compile Preview again.')
        sidecar = name.with_suffix('.sidecar.xml')
        target = working / 'data' / sidecar
        target.parent.mkdir(parents=True, exist_ok=True)
        xml.write(target, encoding='utf-8', xml_declaration=True)
        check()
        progress('Compiling seams with Reach Tool…')
        output = run(working, sidecar)
        check()
        generated = working / 'tags' / name.with_suffix('.structure_seams')
        if 'farm seams success' not in output.casefold() or not generated.is_file():
            raise ValueError('Reach Tool did not finish compiling seams. See Foundry Output.')
        with read_only_tags(), StructureSeamsDocument(generated, tags_root=working / 'tags', game='reach', must_exist=True) as document:
            geometry = tuple(document.read_geometry(topology=True))
            signature = document.compilation_signature()
        compiled_bsps, notices = (), ()
        open_edges = []
        if build_bsps:
            seam_stamp = stamp(generated)
            for i, (bsp, ref) in enumerate(zip(bsp_names, refs, strict=True), 1):
                check()
                progress(f'Compiling {bsp} ({i}/{len(bsp_names)})…')
                output = run(working, sidecar, bsp)
                if ('farm bsp success' not in output.casefold()
                        or not all((generated.parent / f'{bsp}.{extension}').is_file()
                                   for extension in ('scenario_structure_bsp', 'scenario_structure_lighting_info'))):
                    raise ValueError(bsp_compile_failure(bsp, output))
                diagnostics = working / 'import_errors' / f'{bsp}.wrl'
                if diagnostics.is_file():
                    try:
                        open_edges.extend(collision_diagnostics(bsp, diagnostics.read_text(errors='replace'),
                                                                output, bsp_exports[bsp.casefold()]))
                    except (OSError, ValueError) as exc:
                        print(f'Could not read {bsp} collision markers. {exc}', flush=True)
                actual = stamp(generated)
                if actual != seam_stamp:
                    with read_only_tags(), StructureSeamsDocument(generated, tags_root=working / 'tags', game='reach', must_exist=True) as document:
                        if document.compilation_signature() != signature:
                            raise ValueError(f'The compiled seam geometry changed while building {bsp}.')
                    seam_stamp = actual
                previous = dependency_path(root, ref)
                candidate = generated.parent / f'{bsp}.scenario_structure_bsp'
                with (read_only_tags(),
                      TagDocument(candidate, tags_root=generated.parent, game='reach', must_exist=True) as rebuilt):
                    if allow_proxy_decals:
                        restored = structure_proxy_decals.fill(rebuilt)
                    else:
                        with TagDocument(previous, tags_root=previous.parent, game='reach', must_exist=True) as saved_bsp:
                            restored = structure_proxy_decals.preserve(saved_bsp, rebuilt)
                    if restored:
                        progress(f'Restoring {restored:,} proxy decal surfaces in {bsp}…')
                        rebuilt.tag.write_atomic(candidate)
            progress('Checking the rebuilt BSP links and cluster assignments…')
            with read_only_tags(), ScenarioDocument(scenario_path, tags_root=root, game='reach', must_exist=True) as document:
                compiled_bsps, notices, links = review_bsps(document, refs, generated, geometry, check)
        saved = read_seams(scenario_path, root)
        compatible = not geometry and not saved.seams and not saved.notices
        if saved_ref and not saved.notices:
            previous = dependency_path(root, saved_ref)
            with read_only_tags(), StructureSeamsDocument(previous, tags_root=previous.parent, game='reach', must_exist=True) as document:
                compatible = document.compilation_signature() == signature
        if not build_bsps:
            links = {(row.geometry.index, row.geometry.identifier, len(row.geometry.edges)): row.links
                     for row in saved.seams if not row.local} if compatible else {}
            if not compatible:
                notices = ('The compiled seams need matching BSPs before they can go live.',)
        result = Topology(tuple(Seam(str(sidecar), False, row,
                                  tuple(links.get((row.index, row.identifier, len(row.edges)), ()))) for row in geometry), notices)
        check()
        decal_review = verify(generated) if verify is not None and build_bsps else None
        check()
        for path, baseline in changes.items():
            if stamp(path) != baseline:
                raise ValueError(f'{path.name} changed during compilation. Compile Preview again.')
        if decal_review is not None and (package := decal_review.package) is not None:
            if unmatched := sum(item.unmatched_seams for item in compiled_bsps):
                decal_review = replace(decal_review, package=None, unresolved_attachments=(('seam mapping', unmatched),))
            else:
                dependencies = dict(package.dependencies)
                dependencies.update((path, value) for path, value in changes.items() if path != scenario_path)
                package = replace(package, dependencies=tuple(dependencies.items()))
                decal_review = replace(decal_review, package=package)
        return Review(result, len(saved.seams), compatible, compiled_bsps, decal_review, tuple(open_edges))
