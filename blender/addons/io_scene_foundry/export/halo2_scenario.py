"""Template-gated H2 scenario authoring data, without compiled BSP caches."""
from contextlib import contextmanager
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from .halo1_scenario import require_complete_classic_authoring
from .halo3_scenario import bsp_bindings, exported_bsps_are_complete, template_path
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
        self.template = template_path(export)
        self.backups = {}
        self.bindings = {}
        self.environments = {}

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ExportCancelled('Scenario preservation sources and outputs must be inside the project tags folder')
        return path

    def prepare(self, sources):
        require_complete_classic_authoring(self.export, 'halo2')
        source = self.destination if self.destination.is_file() else self.template
        if source is None:
            return False
        outputs = [Path(self.export.asset_path_relative, path.stem).with_suffix('.scenario_structure_bsp')
                   for path in sources]
        with read_only_tags(), ScenarioDocument(source, tags_root=self.root, game='halo2', must_exist=True) as document:
            references = [document.reference(row, 'structure bsp')
                          for row in document.block(document.tag.root(), 'structure bsps')]
            complete = exported_bsps_are_complete(self.export, fresh=self.template is not None)
            self.bindings, _ = bsp_bindings(references, outputs, allow_single_rename=complete)
            if self.template is not None and complete and any(
                    ref and index not in self.bindings for index, ref in enumerate(references)):
                print('Warning: Scenario template BSPs do not match this map. Using its palettes and globals.')
                return False
            if document.block(document.tag.root(), 'scenario resources'):
                print('Warning: Halo 2 split scenario resources will be managed by Tool.')
                return False
            self.source = document.tag
            try:
                self.environments = capture_environment(document, self.path)
            except (ExportCancelled, OSError) as error:
                print(f'Warning: Could not capture Halo 2 cluster environments: {error}')
                self.environments = None
        paths = [self.destination]
        for output in outputs:
            output = self.path(output)
            paths.extend((output, output.with_suffix('.scenario')))
        for path in paths:
            self.backups.setdefault(path, path.read_bytes() if path.is_file() else None)
        # Seed before Tool sees a new scenario, then restore authoring after compilation.
        if self.template is not None:
            with ScenarioDocument(self.destination, tags_root=self.root, game='halo2') as document:
                self.bind_bsps(document, outputs, seed=True)
        return True

    def bind_bsps(self, document, paths, *, seed=False):
        copy_authoring(self.source, document)
        for index, path in self.bindings.items():
            document.set_reference(document.block(document.tag.root(), 'structure bsps')[index], 'structure bsp', path)
        document.ensure_structure_bsps(paths)
        if not seed and self.environments is not None:
            try:
                restore_environment(self.environments, document, self.path)
            except ExportCancelled as error:
                print(f'Warning: Could not carry over the Halo 2 cluster environments: {error}')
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
    if export.target_game != 'halo2' or export.asset_type.name != 'SCENARIO':
        yield
        return
    preservation = Halo2Scenario(export)
    export.halo2_scenario_preservation = preservation
    try:
        yield
    except BaseException:
        preservation.rollback()
        raise
