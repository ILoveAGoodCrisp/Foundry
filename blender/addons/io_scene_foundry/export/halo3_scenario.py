"""Template-only H3/ODST scenario authoring, isolated from compiled caches."""
from contextlib import contextmanager
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from .halo3_unsplit import unsplit_scenario
from .halo3_environment import capture as capture_environment, restore as restore_environment


# These address old geometry or contain baked lighting. Sapien/Tool must build
# them against the exported BSPs; retaining the old indices is unsafe.
COMPILED_BLOCKS = {
    'zone set pvs', 'zone set audibility', 'lighting zone sets',
    'ai pathfinding data', 'zone debugger',
}
BAKED_REFERENCES = {'new lightmaps', 'structure lightmap', 'cubemap bitmap group', 'cubemap bitmap group reference'}

PARTIAL_SCENARIO_AUTHORING_ERROR = ('Partial scenario exports cannot replace whole-scenario authoring lists; '
                                    'import all BSPs before enabling those edits')

def writes_whole_scenario_authoring(export, game):
    if not getattr(getattr(export, 'export_settings', None), 'export_structure', True):
        return False
    from ..tags.scenario_objects import object_types, authoring_property
    owners = [authoring_property(block) for block, *_ in object_types(game)]
    owners.extend(('decals_from_blender', 'decorators_from_blender', 'trigger_volumes_from_blender',
                   'camera_points_from_blender', 'cutscene_flags_from_blender', 'player_starts_from_blender',
                   'cubemap_points_from_blender'))
    return any(getattr(export.scene_settings, name, False) for name in owners)

def template_path(export):
    if export.target_game not in {'halo3', 'halo3odst'} or export.asset_type.name != 'SCENARIO':
        return None
    name = export.scene_settings.template_scenario.strip()
    if not name:
        return None
    root = Path(export.tags_dir).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ExportCancelled('Scenario templates must be inside the project tags folder')
    return path if path.is_file() else None


def strip_compiled(document):
    root = document.tag.root()
    for name in COMPILED_BLOCKS:
        field = root.field(name)
        if field is not None:
            field.as_block().clear()
    for row in document.block(root, 'zone sets'):
        for name in ('pvs index', 'audibility index'):
            field = row.field(name)
            if field is not None:
                field.set(-1)
    # Preserve authored cubemap/probe positions and lighting settings, but not
    # references to rendered lightmaps or cubemap bitmaps.
    def walk(struct):
        for field in struct.fields():
            if field.type_name == 'tag reference' and field.clean_name in BAKED_REFERENCES:
                document.set_reference(struct, field.clean_name, None)
            elif field.type_name == 'struct':
                walk(field.as_struct())
            elif field.type_name in {'block', 'array'}:
                for row in field.as_block() if field.type_name == 'block' else field.as_array():
                    walk(row)
    # Only the root and BSP rows contain baked tag references. Walking every
    # decorator vertex would turn a simple export into an expensive scan.
    for field in root.fields():
        if field.type_name == 'tag reference' and field.clean_name in BAKED_REFERENCES:
            document.set_reference(root, field.clean_name, None)
    for row in document.block(root, 'structure bsps'):
        walk(row)
    for definition in document.block(root, 'decorators'):
        placements = definition.field('placements')
        if placements is not None:
            for row in placements.as_block():
                for name in ('runtime bsp index', 'cluster index', 'cluster decorator set index'):
                    field = row.field(name)
                    if field is not None:
                        field.set(-1)
    document.tag_has_changes = True


class Halo3Scenario:
    def __init__(self, export, template):
        self.export = export
        self.root = Path(export.tags_dir).resolve()
        self.destination = self.path(Path(export.asset_path_relative, export.asset_name).with_suffix('.scenario'))
        self.template = template
        self.game = getattr(export, 'target_game', None) or export.project_game
        self.backups = {}
        self.bindings = {}
        self.source_bytes = None
        self.fresh = not self.destination.is_file()

    def path(self, name):
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ExportCancelled('Scenario outputs and resources must be inside the project tags folder')
        return path

    def backup(self, path):
        if path not in self.backups:
            self.backups[path] = path.read_bytes() if path.is_file() else None

    def capture_environments(self, document):
        return capture_environment(document, self.bindings)

    def prepare(self, sources, designs):
        source = self.template if self.fresh else self.destination
        with read_only_tags(), ScenarioDocument(source, tags_root=self.root, game=self.game, must_exist=True) as document:
            # Retain the serialized layout, including older unnamed/obsolete
            # authored fields absent from the current schema.
            source_bytes = document.tag.write_to_bytes()
            references = [document.reference(row, 'structure bsp')
                          for row in document.block(document.tag.root(), 'structure bsps')]
        names = [path.stem for path in sources]
        names.extend(name for name in designs.values() if name not in names)
        unmatched = []
        for name in names:
            matches = [i for i, ref in enumerate(references) if ref and ref.ShortName.casefold() == name.casefold()]
            if len(matches) > 1:
                raise ExportCancelled(f'{name}: scenario BSP names are ambiguous; cannot preserve indexed gameplay data')
            if matches:
                self.bindings[matches[0]] = Path(self.export.asset_path_relative, name).with_suffix('.scenario_structure_bsp')
            else:
                unmatched.append(name)
        available = [i for i in range(len(references)) if i not in self.bindings]
        if len(unmatched) == len(available) == 1:
            self.bindings[available[0]] = Path(self.export.asset_path_relative, unmatched.pop()).with_suffix('.scenario_structure_bsp')
        if unmatched and references:
            raise ExportCancelled('Cannot match exported BSPs to the scenario template; preserve BSP names or use an unambiguous single-BSP template')
        # An empty template supplies defaults without requiring any BSP slots.
        for name in unmatched:
            self.bindings[len(references)] = Path(self.export.asset_path_relative, name).with_suffix('.scenario_structure_bsp')
            references.append(None)
        if len(self.bindings) < len(references) and writes_whole_scenario_authoring(self.export, self.game):
            raise ExportCancelled(PARTIAL_SCENARIO_AUTHORING_ERROR)
        with read_only_tags(), ScenarioDocument(source, tags_root=self.root, game=self.game, must_exist=True) as document:
            unsplit_scenario(document, fresh=self.fresh)
            self.environments = self.capture_environments(document)
            source_bytes = document.tag.write_to_bytes()
        self.backup(self.destination)
        self.backup(self.destination.with_suffix('.structure_seams'))
        for source in (*sources, *designs):
            output = self.destination.parent / source.stem
            for suffix in ('.scenario', '.scenario_structure_bsp', '.structure_design', '.scenario_structure_lighting_info'):
                self.backup(output.with_suffix(suffix))
        with ScenarioDocument(self.destination, tags_root=self.root, game=self.game) as document:
            document._tag = document.api.TagFile.read_from_bytes(source_bytes)
            strip_compiled(document)
            if self.fresh:
                document.set_scenario_type(self.export.scene_settings.scenario_type)
            self.rebind(document, compiled=False)
            self.source_bytes = document.tag.write_to_bytes()
            # Write the consolidated seed without touching its former split
            # tags. Later saves retain script/AI references but have no category
            # resources to synchronize.
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            document.tag.write_atomic(self.destination)
            document.tag_has_changes = False
        # The seed already includes its profiles, palettes and authored setup.
        # The generic new-scenario postprocess must not refill intentional empties.
        self.export.setup_scenario = False

    def rebind(self, document, *, compiled):
        for index, path in self.bindings.items():
            block = document.block(document.tag.root(), 'structure bsps')
            while len(block) <= index:
                block.add()
            document.set_reference(block[index], 'structure bsp', path)
            if compiled:
                lighting = path.with_suffix('.scenario_structure_lighting_info')
                document.set_reference(block[index], 'structure lighting_info',
                                       lighting if self.path(lighting).is_file() else None)
        document.tag_has_changes = True

    def bind_bsps(self, document, paths):
        document._tag = document.api.TagFile.read_from_bytes(self.source_bytes)
        self.rebind(document, compiled=True)
        restore_environment(self.environments, document, self.bindings, self.path)
        return True

    def rollback(self):
        for path, data in self.backups.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)


@contextmanager
def scenario_preservation(export):
    export.halo3_scenario_preservation = None
    template = template_path(export)
    if template is None:
        yield
        return
    preservation = Halo3Scenario(export, template)
    export.halo3_scenario_preservation = preservation
    try:
        yield
    except BaseException:
        preservation.rollback()
        raise
