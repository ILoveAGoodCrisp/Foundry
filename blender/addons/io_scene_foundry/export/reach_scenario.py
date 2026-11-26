"""Template-backed Reach scenario authoring across native sidecar imports."""
from contextlib import contextmanager
from pathlib import Path
import xml.etree.ElementTree as ET

from ..exceptions import ExportCancelled
from ..scenario_authoring_scope import require_reach_authoring_coverage
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resources import _copy_field, _copy_struct
from .. import utils
from .halo3_scenario import Halo3Scenario, PARTIAL_SCENARIO_AUTHORING_ERROR, strip_compiled, writes_whole_scenario_authoring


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

    def guard_existing_export(self, outputs=None):
        settings = self.export.export_settings
        tags_only = settings.export_mode == 'TAGS'
        if self.fresh or (not tags_only and not (settings.export_structure or settings.export_design)):
            return
        writes_authoring = writes_whole_scenario_authoring(self.export, self.game)
        if outputs is None:
            outputs = self.sidecar_outputs()
        structures = self.selected_outputs(outputs, 'scenario_structure_bsp')
        design_only = not structures and bool(self.selected_outputs(outputs, 'structure_design'))
        # Tags Only compiles structure inputs from the saved sidecar even if
        # the Blender structure toggle is off.
        if not structures and not design_only and not writes_authoring:
            return
        with read_only_tags(), ScenarioDocument(self.destination, tags_root=self.root,
                                                game=self.game, must_exist=True) as document:
            slots = document.block(document.tag.root(), 'structure bsps')
            bsp_count = len(slots)
        if len({path.stem.casefold() for path in structures}) >= bsp_count:
            return
        if design_only:
            raise ExportCancelled('Reach design-only exports require a scenario template to retain existing BSP links. '
                                  'Assign a template or also export structure for all BSPs.')
        if writes_authoring:
            raise ExportCancelled(PARTIAL_SCENARIO_AUTHORING_ERROR)
        if tags_only:
            raise ExportCancelled('Partial Reach Tags Only exports require a scenario template to retain unselected BSPs. '
                                  'Assign a scenario template or export intermediates for all BSPs.')
        raise ExportCancelled('Partial Reach Full exports require a scenario template to retain unselected BSPs. '
                              'Assign a scenario template or export all BSPs.')

    def prepare_sidecar(self, outputs=None):
        if outputs is None:
            outputs = self.sidecar_outputs()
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
        if not structures and not designs:
            return False
        self.designs = designs
        self.prepare(structures, {})
        for path in outputs:
            self.backup(self.path(path))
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
                matches = [i for i, row in enumerate(block)
                           if (ref := document.reference(row, 'structure design'))
                           and ref.ShortName.casefold() == path.stem.casefold()]
                if len(matches) > 1:
                    raise ExportCancelled(f'{path.stem}: ambiguous scenario structure design')
                index = matches[0] if matches else block.add()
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
            strip_compiled(document)
            document.tag_has_changes = True


@contextmanager
def scenario_preservation(export):
    export.reach_scenario_preservation = None
    if export.project_game != 'reach' or export.asset_type.name != 'SCENARIO':
        yield
        return
    name = export.scene_settings.template_scenario.strip()
    root = Path(export.tags_dir).resolve()
    template = (root / utils.relative_path(name)).resolve() if name else None
    if template is not None and not template.is_relative_to(root):
        raise ExportCancelled('Scenario templates must be inside the project tags folder')
    preservation = ReachScenario(export, template)
    has_template = template is not None and template.is_file()
    if (has_template or not preservation.fresh) and writes_whole_scenario_authoring(export, 'reach'):
        require_reach_authoring_coverage(export.scene_settings)
    outputs = None
    if export.export_settings.export_mode == 'TAGS' and export.selected_bsps:
        outputs = preservation.sidecar_outputs()
        preservation.guard_tags_only_selection(outputs)
    if not has_template:
        preservation.guard_existing_export(outputs)
        yield
        return
    export.reach_scenario_preservation = preservation
    try:
        if not preservation.prepare_sidecar(outputs):
            export.reach_scenario_preservation = None
        yield
    except BaseException:
        preservation.rollback()
        raise
