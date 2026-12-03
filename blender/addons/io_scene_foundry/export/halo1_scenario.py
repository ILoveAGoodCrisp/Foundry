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


def require_complete_classic_authoring(export, game):
    settings = export.scene_settings
    rows = imported_bsps(settings, f'{game}_scenario_sources')
    if all(row['imported'] for row in rows):
        return
    from ..tags.scenario_objects import authoring_property, object_types

    owners = [authoring_property(block) for block, *_ in object_types(game)]
    owners.extend(('decals_from_blender', 'decorators_from_blender',
                   'camera_points_from_blender', 'cutscene_flags_from_blender'))
    if any(getattr(settings, name, False) for name in owners):
        raise ExportCancelled('Whole-scenario authoring cannot replace lists from a partial import. '
                              'Import the missing authoring data or disable the affected Author in Blender options.')


class Halo1Scenario:
    def __init__(self, export):
        self.export = export
        self.root = Path(export.tags_dir).resolve()
        self.destination = self.path(Path(export.asset_path_relative, export.asset_name).with_suffix('.scenario'))
        from .halo3_scenario import template_path

        self.template = template_path(export)
        self.sources = {}
        self.outputs = {}
        self.backups = {}
        self.bindings = {}
        self.references = []

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ExportCancelled('Scenario preservation sources and outputs must be inside the project tags folder')
        return path

    def prepare(self, sources):
        from .halo3_scenario import bsp_bindings, exported_bsps_are_complete

        require_complete_classic_authoring(self.export, 'halo1')
        paths = [Path(self.export.asset_path_relative, source.stem).with_suffix('.scenario_structure_bsp')
                 for source in sources]
        self.outputs = {path.stem: self.path(path) for path in paths}
        scenario = self.destination if self.destination.is_file() else self.template
        if scenario is not None:
            with read_only_tags(), TagDocument(scenario, tags_root=self.root,
                    game='halo1', must_exist=True) as document:
                self.references = [document.reference(row, 'structure bsp')
                                   for row in document.block(document.tag.root(), 'structure bsps')]
            complete = exported_bsps_are_complete(self.export, fresh=self.template is not None)
            self.bindings, _ = bsp_bindings(self.references, paths,
                                           allow_single_rename=complete)
            if self.template is not None and complete and any(
                    ref and index not in self.bindings for index, ref in enumerate(self.references)):
                print('Warning: Scenario template BSPs do not match this map. Using scenario defaults.')
                self.template = None
                self.bindings.clear()
            for index, output in self.bindings.items():
                original = self.path(output)
                if not original.is_file():
                    original = self.path(self.references[index].RelativePathWithExtension)
                if original.is_file():
                    with read_only_tags(), TagDocument(original, tags_root=self.root,
                            game='halo1', must_exist=True) as document:
                        self.sources[output.stem] = document.tag
        for path in [self.destination, *self.outputs.values()]:
            self.backups[path] = path.read_bytes() if path.is_file() else None

    def apply_bsp(self, name):
        source = self.sources.get(name)
        if source is None:
            return
        try:
            with TagDocument(self.outputs[name], tags_root=self.root, game='halo1', must_exist=True) as target:
                preserve_environment(source, target.tag)
                target.tag_has_changes = True
        except ExportCancelled as error:
            print(f'Warning: Could not carry over the cluster environment for {name}: {error}')

    def bind_bsps(self, scenario, paths):
        if not self.bindings:
            return False
        block = scenario.block(scenario.tag.root(), 'structure bsps')
        outputs = {}
        for index, path in self.bindings.items():
            reference = self.references[index]
            current = scenario.reference(block[index], 'structure bsp') if index < len(block) else None
            expected = {key(reference.RelativePathWithExtension), key(path)}
            if current is None or key(current.RelativePathWithExtension) not in expected:
                continue
            scenario.set_reference(block[index], 'structure bsp', path)
            outputs[key(path)] = index
        # Tool can append rebuilt tags after the original slots.
        for index in range(len(block) - 1, len(self.references) - 1, -1):
            ref = scenario.reference(block[index], 'structure bsp')
            if ref is not None and (slot := outputs.get(key(ref.RelativePathWithExtension))) is not None and slot != index:
                block.delete(index)
                scenario.tag_has_changes = True
        scenario.ensure_structure_bsps(paths)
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
