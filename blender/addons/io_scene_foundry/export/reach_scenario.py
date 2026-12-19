"""Preserve Reach scenario authoring across native sidecar imports."""
from contextlib import contextmanager
from pathlib import Path
import xml.etree.ElementTree as ET

from ..exceptions import ExportCancelled
from ..scenario_authoring_scope import require_reach_authoring_coverage
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resources import _copy_field, _copy_struct
from .halo3_scenario import Halo3Scenario, strip_compiled, template_path


class ReachScenario(Halo3Scenario):
    def capture_environments(self, document):
        # Reach Tool updates its own cluster tables during sidecar import.
        # H3's environment channels and layout do not describe Reach tags.
        return None

    def sidecar_outputs(self):
        sidecar = ET.parse(Path(self.export.data_dir, self.export.sidecar_path))
        outputs = {}
        for field in sidecar.findall('.//Contents/Content/ContentObject/OutputTagCollection/OutputTag'):
            if field.get('Type') not in {'scenario_structure_bsp', 'structure_design',
                                         'scenario_structure_lighting_info'}:
                continue
            path = Path((field.text or '').strip()).with_suffix('.' + field.get('Type'))
            self.path(path)  # Validate every output before seeding the destination.
            outputs[path] = field.get('Type')
        return outputs

    def selected_outputs(self, outputs, kind):
        selected = {name.casefold() for name in self.export.selected_bsps}
        return [path for path, tag_type in outputs.items()
                if tag_type == kind and (not selected or path.stem.casefold() in selected)]

    def guard_tags_only_selection(self, outputs):
        selected = {name.casefold() for name in self.export.selected_bsps}
        for tag_type, label in (('scenario_structure_bsp', 'BSPs'), ('structure_design', 'structure designs')):
            unselected = {path.stem for path, kind in outputs.items()
                          if kind == tag_type and path.stem.casefold() not in selected}
            if unselected:
                names = ', '.join(sorted(unselected, key=str.casefold))
                raise ExportCancelled(f'The Reach Tags Only sidecar contains unselected {label} ({names}). '
                                      'Export intermediates for the selected BSPs or select all BSPs.')

    def geometry_outputs(self, outputs):
        structures = self.selected_outputs(outputs, 'scenario_structure_bsp')
        designs = self.selected_outputs(outputs, 'structure_design')
        settings = self.export.export_settings
        # Tags Only imports the already-written sidecar. The current Blender
        # geometry toggles only control what would be written to a new one.
        if settings.export_mode != 'TAGS':
            if not settings.export_structure:
                structures = []
            if not settings.export_design:
                designs = []
        return structures, designs

    def prepare_sidecar(self, outputs, structures, designs):
        self.designs = designs
        if not self.prepare(structures, {}):
            return False
        for path in outputs:
            self.backup(self.path(path))
        # Reach can skip unchanged meshes and retain previously injected rows.
        # The scenario transaction restores the published tag if import fails.
        from ..tags.prefab_sync import prepare_reimport
        for structure in structures:
            path = self.path(structure)
            prepare_reimport(path, self.backups[path], self.destination, self.root,
                             self.export.data_dir, self.game)
        self.bind_designs()
        with read_only_tags(), ScenarioDocument(self.destination, tags_root=self.root,
                                                game=self.game, must_exist=True) as document:
            self.source_bytes = document.tag.write_to_bytes()
        return True

    def bind_designs(self):
        if not self.designs:
            return
        with ScenarioDocument(self.destination, tags_root=self.root, game=self.game) as document:
            block = document.block(document.tag.root(), 'structure designs')
            for path in self.designs:
                target = document.reference_from_path(path)
                references = [(i, ref) for i, row in enumerate(block)
                              if (ref := document.reference(row, 'structure design')) is not None]
                exact = [i for i, ref in references
                         if ref.RelativePathWithExtension.casefold() == target.RelativePathWithExtension.casefold()]
                names = [i for i, ref in references if ref.ShortName.casefold() == path.stem.casefold()]
                index = exact[0] if exact else names[0] if len(names) == 1 else block.add()
                document.set_reference(block[index], 'structure design', path)
            document.tag_has_changes = True

    def finish(self):
        with ScenarioDocument(self.destination, tags_root=self.root, game=self.game,
                              must_exist=True) as document:
            # Tool owns seam geometry and refreshed cluster bookkeeping. The
            # seed owns gameplay and BSP slot order, including unexported slots.
            compiled = document.tag
            document._tag = document.api.TagFile.read_from_bytes(self.source_bytes)
            if not self.bindings:
                # Tool also writes a seam manifest for design-only sidecars.
                # No BSPs were compiled, so keep the existing structural data.
                seams = self.destination.with_suffix('.structure_seams')
                if (original := self.backups[seams]) is None:
                    seams.unlink(missing_ok=True)
                else:
                    seams.write_bytes(original)
                document.tag_has_changes = True
                return
            for name in ('structure seams', 'local structure seams'):
                source = compiled.root().field(name)
                target = document.tag.root().field(name)
                if source is None or target is None:
                    continue
                _copy_field(source, target)
            self.rebind(document, compiled=True)
            # Native sidecar order need not be the scenario's stable BSP slot
            # order, especially when exporting a subset of an existing map.
            slots = {str(self.path(path)).casefold(): index
                     for index, path in self.bindings.items()}
            clusters = compiled.root().field('scenario cluster data').as_block()
            for row in clusters:
                ref = document.reference(row, 'bsp')
                index = slots.get(str(self.path(ref.RelativePathWithExtension)).casefold()) if ref else None
                if index is None:
                    continue
                target = document.block(document.tag.root(), 'scenario cluster data')
                while len(target) <= index:
                    target.add()
                _copy_struct(row, target[index])
            strip_compiled(document, self.bindings)
            if self.retain_paths is not None:
                document.retain_structure_bsps(self.retain_paths)
            document.tag_has_changes = True


@contextmanager
def scenario_preservation(export):
    export.reach_scenario_preservation = None
    if export.project_game != 'reach' or export.asset_type.name != 'SCENARIO':
        yield
        return
    template = template_path(export)
    preservation = ReachScenario(export, template)
    if template is not None or not preservation.fresh:
        require_reach_authoring_coverage(export.scene_settings)
    outputs = preservation.sidecar_outputs()
    if export.export_settings.export_mode == 'TAGS' and export.selected_bsps:
        preservation.guard_tags_only_selection(outputs)
    structures, designs = preservation.geometry_outputs(outputs)
    export.compiled_prefab_bsps = {path.stem for path in structures}
    if not (structures or designs) or not (
            template is not None or not preservation.fresh):
        yield
        return
    export.reach_scenario_preservation = preservation
    try:
        if not preservation.prepare_sidecar(outputs, structures, designs):
            export.reach_scenario_preservation = None
        yield
    except BaseException:
        preservation.rollback()
        raise
