"""Preserve imported H1 scenario authoring data across structure compilation."""
from contextlib import contextmanager
import json
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags


ENVIRONMENT_FIELDS = (
    'vehicle floor', 'vehicle ceiling', 'default ambient color',
    'default distant light 0 color', 'default distant light 0 direction',
    'default distant light 1 color', 'default distant light 1 direction',
    'default reflection tint', 'default shadow vector', 'default shadow color',
    'fog palette', 'weather palette', 'background sound palette', 'sound environment palette',
)
CLUSTER_FIELDS = ('background sound', 'sound environment', 'weather', 'transition structure bsp')


def key(path):
    return str(path).replace('\\', '/').casefold()


def imported_bsps(settings, attribute='halo1_scenario_sources'):
    # Clearing the template opts out of preservation, including saved identities
    # used by partial-import marker writes. Keep them stored for re-enabling it.
    if not getattr(settings, 'template_scenario', '').strip():
        return []
    raw = getattr(settings, attribute, '')
    if not raw:
        return []
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list) or any(
                row['index'] != index or not isinstance(row['path'], str)
                or not isinstance(row['region'], str) or not isinstance(row['imported'], bool)
                for index, row in enumerate(rows)):
            raise ValueError('invalid BSP identities')
        return rows
    except (ValueError, TypeError, KeyError) as exc:
        raise ExportCancelled(f'Cannot read imported scenario BSP identities: {exc}') from exc


def portal_signatures(tag):
    """Match clusters by portal geometry, never by compiler-assigned indices."""
    clusters = tag.root().field('clusters').as_block()
    portals = tag.root().field('cluster portals').as_block()
    signatures = [set() for _ in clusters]
    for portal in portals:
        vertices = portal.field('vertices').as_block()
        shape = tuple(sorted(tuple(round(v, 4) for v in row.field('point').value.to_array())
                             for row in vertices))
        for field in ('front cluster', 'back cluster'):
            index = portal.field(field).value
            if 0 <= index < len(signatures):
                signatures[index].add(shape)
    return [frozenset(signature) for signature in signatures]


def cluster_values(source, target):
    before = source.root().field('clusters').as_block()
    after = target.root().field('clusters').as_block()
    result = {}
    mapping = None
    for name in CLUSTER_FIELDS:
        values = [row.field(name).value for row in before]
        if not values:
            if len(after):
                raise ExportCancelled('Source BSP has no clusters for environmental settings')
            result[name] = []
        elif len(set(values)) == 1:
            # A uniform assignment remains unambiguous even if Tool splits a cluster.
            result[name] = [values[0]] * len(after)
        else:
            if mapping is None:
                old, new = portal_signatures(source), portal_signatures(target)
                mapping = []
                for signature in new:
                    matches = [i for i, candidate in enumerate(old) if signature and candidate == signature]
                    if len(matches) != 1:
                        raise ExportCancelled('Cannot safely match rebuilt BSP clusters to their environmental '
                                              'settings; the previous output tags have been retained')
                    mapping.append(matches[0])
                if len(set(mapping)) != len(mapping):
                    raise ExportCancelled('Rebuilt BSP clusters have ambiguous environmental assignments')
            result[name] = [values[index] for index in mapping]
    for name, palette in (('weather', 'weather palette'), ('background sound', 'background sound palette'),
                          ('sound environment', 'sound environment palette')):
        count = len(source.root().field(palette).as_block())
        if any(index < -1 or index >= count for index in result[name]):
            raise ExportCancelled(f'Source BSP has an invalid {name} palette index')
    return result


def fog_values(source, target):
    before = source.root().field('fog regions').as_block()
    after = target.root().field('fog regions').as_block()
    if not len(before) or not len(after):
        return []
    fields = ('fog', 'weather palette')
    values = [tuple(row.field(name).value for name in fields) for row in before]
    for column, palette in enumerate(('fog palette', 'weather palette')):
        count = len(source.root().field(palette).as_block())
        if any(row[column] < -1 or row[column] >= count for row in values):
            raise ExportCancelled(f'Source BSP has an invalid fog-region {palette} index')
    if len(set(values)) == 1:
        return [values[0]] * len(after)
    old, new = portal_signatures(source), portal_signatures(target)
    original_clusters = source.root().field('clusters').as_block()
    candidates = [set() for _ in after]
    for index, cluster in enumerate(target.root().field('clusters').as_block()):
        region = cluster.field('fog').value
        if region == -1:
            continue
        if not 0 <= region < len(candidates):
            raise ExportCancelled('Rebuilt BSP has an invalid fog-region index')
        matches = [i for i, signature in enumerate(old) if new[index] and new[index] == signature]
        if len(matches) != 1:
            raise ExportCancelled('Cannot safely match rebuilt fog regions to their original settings')
        old_region = original_clusters[matches[0]].field('fog').value
        if not 0 <= old_region < len(values):
            raise ExportCancelled('Rebuilt fog region has no matching source region')
        candidates[region].add(values[old_region])
    if any(len(choices) != 1 for choices in candidates):
        raise ExportCancelled('Rebuilt fog regions have ambiguous environmental settings')
    return [next(iter(choices)) for choices in candidates]


def preserve_environment(source, target):
    values = cluster_values(source, target)
    fog = fog_values(source, target)
    for name in ENVIRONMENT_FIELDS:
        field, original = target.root().field(name), source.root().field(name)
        if original.type_name == 'block':
            field.as_block().copy_from(original.as_block())
        else:
            field.copy_value_from(original)
    for name, assignments in values.items():
        for index, value in enumerate(assignments):
            target.root().field('clusters').as_block()[index].field(name).set(value)
    for index, assignments in enumerate(fog):
        row = target.root().field('fog regions').as_block()[index]
        for name, value in zip(('fog', 'weather palette'), assignments):
            row.field(name).set(value)


class Halo1Scenario:
    def __init__(self, export):
        self.export = export
        self.root = Path(export.tags_dir).resolve()
        self.destination = self.path(Path(export.asset_path_relative, export.asset_name).with_suffix('.scenario'))
        self.rows = imported_bsps(export.scene_settings)
        self.sources = {}
        self.outputs = {}
        self.backups = {}
        self.template = export.scene_settings.template_scenario.strip()
        if self.rows:
            names = [row['region'].casefold() for row in self.rows if row['imported']]
            if len(names) != len(set(names)):
                raise ExportCancelled('Imported BSPs have duplicate region names; their output mapping is ambiguous')
            with read_only_tags(), TagDocument(self.path(self.template), tags_root=self.root,
                    game='halo1', must_exist=True) as source:
                self.validate_slots(source)

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ExportCancelled('Scenario preservation sources and outputs must be inside the project tags folder')
        return path

    def validate_slots(self, document):
        block = document.block(document.tag.root(), 'structure bsps')
        for row in self.rows:
            index = row['index']
            if index >= len(block):
                raise ExportCancelled('Scenario BSP list changed; reimport before exporting to preserve indexed gameplay data')
            ref = document.reference(block[index], 'structure bsp')
            expected = {key(row['path']), key(Path(self.export.asset_path_relative, row['region']).with_suffix('.scenario_structure_bsp'))}
            if ref is None or key(ref.RelativePathWithExtension) not in expected:
                raise ExportCancelled('Scenario BSP order changed; reimport before exporting to preserve indexed gameplay data')

    def prepare(self, sources):
        if self.rows:
            if not all(row['imported'] for row in self.rows):
                from ..tags.scenario_objects import object_types, authoring_property
                owners = [authoring_property(block) for block, *_ in object_types('halo1')]
                owners.extend(('decals_from_blender', 'decorators_from_blender', 'camera_points_from_blender',
                               'cutscene_flags_from_blender'))
                if any(getattr(self.export.scene_settings, name, False) for name in owners):
                    raise ExportCancelled('Partial H1 scenario imports cannot replace whole-scenario object, '
                                          'decal, decorator or camera lists; import all BSPs before enabling those edits')
            with read_only_tags(), TagDocument(self.destination if self.destination.is_file() else self.path(self.template),
                    tags_root=self.root, game='halo1', must_exist=True) as scenario:
                self.validate_slots(scenario)
                self.slot_count = len(scenario.block(scenario.tag.root(), 'structure bsps'))
        for source in sources:
            matches = [row for row in self.rows if row['imported'] and row['region'].casefold() == source.stem.casefold()]
            destination = self.path(Path(self.export.asset_path_relative, source.stem).with_suffix('.scenario_structure_bsp'))
            if self.rows and len(matches) != 1:
                raise ExportCancelled(f'{source.stem}: cannot match the exported BSP to its imported source')
            self.outputs[source.stem] = destination
            original = None
            if self.template:
                original = destination if destination.is_file() else self.path(matches[0]['path']) if matches else None
            if original is not None:
                with read_only_tags(), TagDocument(original, tags_root=self.root, game='halo1', must_exist=True) as document:
                    self.sources[source.stem] = document.tag
        for path in [self.destination, *self.outputs.values()]:
            self.backups[path] = path.read_bytes() if path.is_file() else None

    def apply_bsp(self, name):
        source = self.sources.get(name)
        if source is None:
            return
        with TagDocument(self.outputs[name], tags_root=self.root, game='halo1', must_exist=True) as target:
            preserve_environment(source, target.tag)
            target.tag_has_changes = True

    def bind_bsps(self, scenario, paths):
        if not self.rows:
            return False
        self.validate_slots(scenario)
        by_name = {Path(path).stem.casefold(): path for path in paths}
        for row in self.rows:
            path = by_name.get(row['region'].casefold())
            if row['imported'] and path is not None:
                block = scenario.block(scenario.tag.root(), 'structure bsps')
                scenario.set_reference(block[row['index']], 'structure bsp', path)
        # Tool may append its new output references after the template's slots.
        # Remove only those appended duplicates; original gameplay indices stay put.
        outputs = {key(path) for path in paths}
        block = scenario.block(scenario.tag.root(), 'structure bsps')
        for index in range(len(block)-1, getattr(self, 'slot_count', len(self.rows))-1, -1):
            ref = scenario.reference(block[index], 'structure bsp')
            if ref is not None and key(ref.RelativePathWithExtension) in outputs:
                block.delete(index)
                scenario.tag_has_changes = True
        return True

    def rollback(self):
        for path, data in self.backups.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)


@contextmanager
def scenario_preservation(export):
    if export.target_game != 'halo1' or export.asset_type.name != 'SCENARIO':
        yield
        return
    preservation = Halo1Scenario(export)
    export.halo1_scenario_preservation = preservation
    try:
        yield
    except Exception:
        preservation.rollback()
        raise
