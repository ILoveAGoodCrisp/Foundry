"""Prepare Halo 2 render JMS sections for Tool.

Tool fills a missing level from the next supplied higher-numbered level (or
the highest supplied level). Thus only the last level of each identical run
needs triangles. Non-adjacent matches must remain separate: removing one
would change the intervening levels. No compiled section/group edits are needed.
"""
from collections import defaultdict
from dataclasses import replace
import re

from ..exceptions import ExportCancelled
from .jms_format import JMS


MAX_SECTIONS = 255
MATERIAL_OPTIONS = re.compile(r'\s+(?:lm|lp|hl|ds):\S+', re.I)
MATERIAL_SYMBOLS = '%#?!@*$^-&=.;)><|~({]}[ \t'


def _signature(asset, triangles):
    # Compare the evaluated export, including topology and shader flags. Do
    # not trust source tag indices or shared Blender mesh data after edits.
    vertices, indices, faces = [], {}, []
    for triangle in triangles:
        corners = []
        for index in triangle.vertices:
            if index not in indices:
                indices[index] = len(vertices)
                vertices.append(asset.vertices[index])
            corners.append(indices[index])
        material = asset.materials[triangle.material] if triangle.material >= 0 else None
        shader = None if material is None else (
            material.name, material.texture,
            tuple(part for part in material.definition.split()
                  if not re.fullmatch(r'L[1-6]', part, re.I)))
        faces.append((shader, tuple(corners)))
    return asset.nodes, vertices, faces


def _sections(outputs):
    sections = defaultdict(list)
    for path, asset in outputs:
        if path.parent.name != 'render' or not isinstance(asset, JMS):
            continue
        for (region, permutation, lod), triangles in asset.triangle_groups().items():
            sections[(region.casefold(), permutation.casefold(), lod.lower())].append(
                (asset, triangles))
    return sections


def _mixed_precision(sections):
    for section, parts in sections.items():
        has_precise = False
        standard = []
        for asset, triangles in parts:
            for index in sorted({face.material for face in triangles if face.material >= 0}):
                material = asset.materials[index]
                options = MATERIAL_OPTIONS.search(material.name)
                end = options.start() if options else len(material.name)
                name = material.name[:end].rstrip()
                flags = name[len(name.rstrip(MATERIAL_SYMBOLS)):]
                if ')' in flags:
                    has_precise = True
                else:
                    # Keep the writer's flag order, with any options still at the end.
                    insert = len(name.rstrip('<|~{}[] \t'))
                    standard.append((material, insert))
        if has_precise and standard:
            yield section, standard


def _check_count(count, *, from_disk=False):
    if count > MAX_SECTIONS:
        advice = ('Re-export all render geometry to refresh shared detail levels, or reduce '
                  if from_disk else 'Reduce ')
        raise ExportCancelled(
            f'Halo 2 render geometry needs {count} sections; the limit is {MAX_SECTIONS}. '
            f'{advice}the number of distinct region/permutation/detail-level meshes '
            'before exporting. Identical adjacent detail levels are shared automatically.')


def prepare_sources(outputs):
    """Make render JMS precision consistent and compact equivalent LODs.

    Keep empty files (and their skeleton/markers) so a selected-permutation
    export also replaces its obsolete LOD geometry from a previous export.
    """
    sections = _sections(outputs)
    normalized = 0
    for _, materials in _mixed_precision(sections):
        # A mix can crash H2 Tool when it builds the render section. Preserve
        # the requested precision by raising the other faces to match.
        for material, insert in materials:
            material.name = material.name[:insert] + ')' + material.name[insert:]
        normalized += 1
    share_lods(outputs, sections=sections)
    return normalized


def share_lods(outputs, *, sections=None):
    """Compact adjacent LODs with identical geometry and material flags."""
    if sections is None:
        sections = _sections(outputs)
    if any(path.parent.name == 'render' and path.suffix.lower() == '.ass' for path, _ in outputs):
        # An ASS file may contribute additional faces to these same LODs.
        # Comparing only the JMS subset would not establish equivalence.
        _check_count(len(sections))
        return len(sections)
    by_permutation = defaultdict(list)
    for (region, permutation, lod), parts in sections.items():
        if re.fullmatch(r'l[1-6]', lod):
            by_permutation[(region, permutation)].append((int(lod[1]), parts))
    removed = defaultdict(set)
    count = len(sections)
    for levels in by_permutation.values():
        levels.sort(key=lambda row: row[0])
        for (_, lower), (_, higher) in zip(levels, levels[1:]):
            if len(lower) != 1 or len(higher) != 1:
                # Keep LOD assignments for sections split across files.
                continue
            low_asset, low_faces = lower[0]
            high_asset, high_faces = higher[0]
            if _signature(low_asset, low_faces) == _signature(high_asset, high_faces):
                removed[id(low_asset)].update(id(face) for face in low_faces)
                count -= 1
    _check_count(count)
    for _, asset in outputs:
        discarded = removed.get(id(asset))
        if not discarded:
            continue
        faces = [face for face in asset.triangles if id(face) not in discarded]
        vertex_ids = sorted({i for face in faces for i in face.vertices})
        material_ids = sorted({face.material for face in faces if face.material >= 0})
        vertices = {old: new for new, old in enumerate(vertex_ids)}
        materials = {old: new for new, old in enumerate(material_ids)}
        asset.triangles = [replace(face, vertices=tuple(vertices[i] for i in face.vertices),
                                  material=materials.get(face.material, -1)) for face in faces]
        asset.vertices = [asset.vertices[i] for i in vertex_ids]
        asset.materials = [asset.materials[i] for i in material_ids]
    return count


def validate_sources(directory):
    """Check the whole on-disk inventory, including Tags Only/partial exports."""
    # ASS can include model instances; its section allocation belongs to Tool.
    # Do not interpret those sources as JMS or rewrite their LOD assignments.
    outputs = [(path, JMS.from_file(path)) for path in sorted(directory.glob('*.jms'))]
    sections = _sections(outputs)
    _check_count(len(sections), from_disk=True)
    for (region, permutation, lod), _ in _mixed_precision(sections):
        section = ' / '.join(part for part in (region, permutation, lod.upper()) if part)
        raise ExportCancelled(f'Halo 2 render section {section} has mixed Precise Position flags. '
                              'Re-export its render source files before compiling tags.')
