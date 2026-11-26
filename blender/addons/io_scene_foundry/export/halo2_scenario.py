"""Template-gated H2 scenario authoring data, without compiled BSP caches."""
from contextlib import contextmanager
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from .halo1_scenario import imported_bsps, key
from .halo2_environment import capture as capture_environment, restore as restore_environment


# These records depend on compiled geometry or contain baked lighting. They
# must be rebuilt against the new BSP, rather than copied as stale records.
COMPILED_BLOCKS = {
    'predicted resources', 'OLD structure physics', 'ai pathfinding data',
    'scenario cluster data', 'structure bsp lighting', 'simulation definition table',
    'decorators',
}


def copy_authoring(source, target):
    def copy_struct(destination, original, *, root=False):
        path = destination.path
        for index, item in enumerate(original.fields()):
            if item.type_name in {'pad', 'skip', 'explanation', 'custom', 'terminator'}:
                continue
            fields = list(target.tag.root().descend(path).fields())
            # H2 includes repeated names (e.g. fog colors) and unnamed values.
            # Prefer their schema slots; name-only lookup overwrites the first.
            field = fields[index] if index < len(fields) else None
            if field is None or (field.clean_name, field.type_name) != (item.clean_name, item.type_name):
                matches = [f for f in fields if item.clean_name and
                           (f.clean_name, f.type_name) == (item.clean_name, item.type_name)]
                if len(matches) != 1:
                    raise ExportCancelled(f'Cannot preserve scenario field {item.path}: incompatible tag layout')
                field = matches[0]
            if root and item.clean_name in COMPILED_BLOCKS:
                field.as_block().clear()
            else:
                copy_field(field, item)

    def copy_field(field, original):
        if field.type_name == 'block':
            path = field.path
            field.as_block().clear()
            for row in original.as_block():
                block = target.tag.root().field_path(path).as_block()
                index = block.add()
                copy_struct(block[index], row)
        elif field.type_name == 'struct':
            copy_struct(field.as_struct(), original.as_struct())
        elif field.type_name == 'array':
            path = field.path
            for index, row in enumerate(original.as_array()):
                copy_struct(target.tag.root().field_path(path).as_array()[index], row)
        elif field.type_name in {'byte flags', 'word flags', 'long flags'}:
            names = original.options().names
            for name in field.options().names:
                field.set_flag(name, name in names and original.get_flag(name))
        else:
            field.set(original.value)

    copy_struct(target.tag.root(), source.root(), root=True)
    for row in target.block(target.tag.root(), 'structure bsps'):
        target.set_reference(row, 'structure lightmap', None)
    target.tag_has_changes = True


class Halo2Scenario:
    def __init__(self, export):
        self.export = export
        self.root = Path(export.tags_dir).resolve()
        self.destination = self.path(Path(export.asset_path_relative, export.asset_name).with_suffix('.scenario'))
        self.template = self.path(export.scene_settings.template_scenario.strip())
        self.rows = imported_bsps(export.scene_settings, 'halo2_scenario_sources')
        self.backups = {}
        self.bindings = {}
        self.environments = {}

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ExportCancelled('Scenario preservation sources and outputs must be inside the project tags folder')
        return path

    def validate_slots(self, document):
        block = document.block(document.tag.root(), 'structure bsps')
        for row in self.rows:
            index = row['index']
            reference = document.reference(block[index], 'structure bsp') if index < len(block) else None
            output = Path(self.export.asset_path_relative, row['region']).with_suffix('.scenario_structure_bsp')
            if reference is None or key(reference.RelativePathWithExtension) not in {key(row['path']), key(output)}:
                raise ExportCancelled('Scenario BSP order changed; reimport before exporting to preserve indexed gameplay data')

    def prepare(self, sources):
        with read_only_tags(), ScenarioDocument(self.template, tags_root=self.root, game='halo2', must_exist=True) as template:
            if not self.rows:
                names = {source.stem.casefold() for source in sources}
                for index, row in enumerate(template.block(template.tag.root(), 'structure bsps')):
                    ref = template.reference(row, 'structure bsp')
                    if ref is None:
                        raise ExportCancelled('Scenario template has an empty BSP reference')
                    self.rows.append(dict(index=index, path=ref.RelativePathWithExtension,
                        region=ref.ShortName, imported=ref.ShortName.casefold() in names))
            self.validate_slots(template)
        names = [row['region'].casefold() for row in self.rows if row['imported']]
        if len(names) != len(set(names)):
            raise ExportCancelled('Imported BSPs have duplicate region names; their output mapping is ambiguous')
        if not all(row['imported'] for row in self.rows):
            from ..tags.scenario_objects import object_types, authoring_property
            owners = [authoring_property(block) for block, *_ in object_types('halo2')]
            owners.extend(('decals_from_blender', 'decorators_from_blender',
                           'camera_points_from_blender', 'cutscene_flags_from_blender'))
            if any(getattr(self.export.scene_settings, name, False) for name in owners):
                raise ExportCancelled('Partial H2 scenario imports cannot replace whole-scenario object, '
                                      'decal, decorator or camera lists; import all BSPs before enabling those edits')
        source = self.destination if self.destination.is_file() else self.template
        with read_only_tags(), ScenarioDocument(source, tags_root=self.root, game='halo2', must_exist=True) as document:
            self.validate_slots(document)
            if document.block(document.tag.root(), 'scenario resources'):
                raise ExportCancelled('H2 scenario template preservation requires an unsplit scenario tag')
            self.source = document.tag
            self.environments = capture_environment(document, self.path)
        paths = [self.destination]
        for source in sources:
            matches = [row for row in self.rows if row['imported'] and row['region'].casefold() == source.stem.casefold()]
            if len(matches) != 1:
                raise ExportCancelled(f'{source.stem}: cannot match the exported BSP to its scenario template')
            relative = Path(self.export.asset_path_relative, source.stem).with_suffix('.scenario_structure_bsp')
            self.bindings[matches[0]['index']] = relative
            output = self.path(relative)
            paths.extend((output, output.with_suffix('.scenario')))
        for path in paths:
            self.backups.setdefault(path, path.read_bytes() if path.is_file() else None)
        # Seed before Tool sees the scenario, then restore authoring data after
        # compilation so Tool cannot silently replace it with default records.
        with ScenarioDocument(self.destination, tags_root=self.root, game='halo2') as document:
            self.bind_bsps(document, (), seed=True)

    def bind_bsps(self, document, paths, *, seed=False):
        copy_authoring(self.source, document)
        for index, path in self.bindings.items():
            document.set_reference(document.block(document.tag.root(), 'structure bsps')[index], 'structure bsp', path)
        if not seed:
            restore_environment(self.environments, document, self.path)
        return True

    def rollback(self):
        for path, data in self.backups.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)


@contextmanager
def scenario_preservation(export):
    export.halo2_scenario_preservation = None
    if (export.target_game != 'halo2' or export.asset_type.name != 'SCENARIO'
            or not export.scene_settings.template_scenario.strip()):
        yield
        return
    preservation = Halo2Scenario(export)
    export.halo2_scenario_preservation = preservation
    try:
        yield
    except BaseException:
        preservation.rollback()
        raise
