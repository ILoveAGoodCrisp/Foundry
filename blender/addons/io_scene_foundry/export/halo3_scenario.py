"""Preserve H3/ODST scenario authoring across geometry compilation."""
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from .halo3_unsplit import unsplit_scenario
from .halo3_environment import capture as capture_environment, restore as restore_environment
from ..tags.halo4_zone_set_templates import _match_slots


# These address old geometry or contain baked lighting. Sapien/Tool must build
# them against the exported BSPs; retaining the old indices is unsafe.
COMPILED_BLOCKS = {
    'zone set pvs', 'zone set audibility', 'lighting zone sets',
    'ai pathfinding data', 'zone debugger',
}
BAKED_REFERENCES = {'new lightmaps', 'structure lightmap', 'cubemap bitmap group', 'cubemap bitmap group reference'}


def scenario_path(export):
    return Path(export.tags_dir, export.asset_path_relative, export.asset_name).with_suffix('.scenario')


def template_path(export):
    return None if scenario_path(export).is_file() else find_scenario_template(export)


def find_scenario_template(export):
    if hasattr(export, 'resolved_scenario_template'):
        return export.resolved_scenario_template
    export.resolved_scenario_template = None
    name = getattr(export.scene_settings, 'template_scenario', '').strip()
    if not name:
        return None
    root = Path(export.tags_dir).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        print(f'Warning: Scenario template {name} is not a file inside the project tags folder. Using scenario defaults.')
        return None

    from blam_tags import TagReadError

    game = getattr(export, 'target_game', None) or export.project_game
    try:
        with read_only_tags(), ScenarioDocument(path, tags_root=root, game=game, must_exist=True):
            pass
    except (TagReadError, OSError, ValueError) as error:
        print(f'Warning: Could not read scenario template {name}: {error}. Using scenario defaults.')
        return None
    export.resolved_scenario_template = path
    return path


def bsp_bindings(references, paths, *, allow_single_rename):
    previous = [ref.RelativePathWithExtension if ref else '' for ref in references]
    incoming = [str(PureWindowsPath(path)) for path in paths]
    matches = _match_slots([path.casefold() for path in previous],
                           [path.casefold() for path in incoming], geometry=True,
                           allow_single_rename=allow_single_rename)
    bindings = {old: paths[new] for old, new in matches.items()}
    return bindings, set(matches.values())


def exported_bsps_are_complete(export, *, fresh=False):
    settings = getattr(export, 'export_settings', None)
    scene = export.scene_settings
    return ((fresh or getattr(settings, 'export_mode', None) != 'TAGS')
            and not getattr(export, 'limit_bsps_to_selection', bool(getattr(export, 'selected_bsps', ())))
            and not getattr(export, 'limit_perms_to_selection', False)
            and not getattr(scene, 'export_visible_only', False)
            and not getattr(scene, 'export_selected_only', False)
            and not getattr(settings, 'preserve_non_asset_bsps', False))


def strip_compiled(document, bsp_indices):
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
    bsps = document.block(root, 'structure bsps')
    for index in bsp_indices:
        if index < len(bsps):
            walk(bsps[index])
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
        environments = {}
        for slot, path in self.bindings.items():
            try:
                environments.update(capture_environment(document, (slot,)))
            except ExportCancelled as error:
                print(f'Warning: Could not carry over the cluster environment for {path.stem}: {error}')
        return environments

    def prepare(self, sources, designs):
        source = self.template if self.fresh else self.destination
        with read_only_tags(), ScenarioDocument(source, tags_root=self.root, game=self.game, must_exist=True) as document:
            references = [document.reference(row, 'structure bsp')
                          for row in document.block(document.tag.root(), 'structure bsps')]
            names = dict.fromkeys([path.stem for path in sources] + list(designs.values()))
            paths = [Path(self.export.asset_path_relative, name).with_suffix('.scenario_structure_bsp')
                     for name in names]
            complete = bool(sources) and exported_bsps_are_complete(self.export, fresh=self.fresh)
            self.bindings, mapped = bsp_bindings(references, paths, allow_single_rename=complete)
            if self.fresh and complete and any(ref and index not in self.bindings
                                              for index, ref in enumerate(references)):
                print('Warning: Scenario template BSPs do not match this map. Using its palettes and globals.')
                return False
            for path in (path for index, path in enumerate(paths) if index not in mapped):
                self.bindings[len(references)] = path
                references.append(None)
            if self.fresh:
                try:
                    unsplit_scenario(document, fresh=True)
                except (ValueError, OSError) as error:
                    print(f'Warning: Scenario template authoring could not be copied: {error}. Using its palettes and globals.')
                    return False
            self.environments = self.capture_environments(document)
            # Retain older unnamed and obsolete fields absent from the current schema.
            source_bytes = document.tag.write_to_bytes()
        self.retain_paths = paths if complete else None
        self.backup(self.destination)
        self.backup(self.destination.with_suffix('.structure_seams'))
        for source in (*sources, *designs):
            output = self.destination.parent / source.stem
            for suffix in ('.scenario', '.scenario_structure_bsp', '.structure_design', '.scenario_structure_lighting_info'):
                self.backup(output.with_suffix(suffix))
        with ScenarioDocument(self.destination, tags_root=self.root, game=self.game) as document:
            document._tag = document.api.TagFile.read_from_bytes(source_bytes)
            if self.bindings:
                strip_compiled(document, self.bindings)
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
        return True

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
        for slot, environment in self.environments.items():
            if environment is None:
                continue
            path = self.bindings[slot]
            try:
                restore_environment({slot: environment}, document, {slot: path}, self.path)
            except ExportCancelled as error:
                print(f'Warning: Could not carry over the cluster environment for {path.stem}: {error}')
        if self.retain_paths is not None:
            document.retain_structure_bsps(self.retain_paths)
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
    if export.target_game not in {'halo3', 'halo3odst'} or export.asset_type.name != 'SCENARIO':
        yield
        return
    template = template_path(export)
    if template is None and not scenario_path(export).is_file():
        yield
        return
    preservation = Halo3Scenario(export, template)
    export.halo3_scenario_preservation = preservation
    try:
        yield
    except BaseException:
        preservation.rollback()
        raise
