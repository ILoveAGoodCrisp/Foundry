"""Build editable prefab donors with the target game's native structure importer."""
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

from .. import utils
from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument
from ..tags.prefab_sync import BSP, resolve_wrapper, write_wrapper


def _compile_ass(export, scratch, bsp):
    from .halo2_instances import collect_lightprobe_settings, write_lightprobe_flags
    from .halo3_shader_paths import repair_shader_references, shader_import_paths

    source = Path(export.asset_path, 'structure', export.asset_name + '.ass')
    if not source.is_file():
        raise ExportCancelled(f'Missing prefab source {source}. Run a full export first.')
    staged = scratch / 'structure' / source.name
    staged.parent.mkdir()
    shutil.copyfile(source, staged)
    halo2 = export.project_game == 'halo2'
    command = ['structure-new-from-ass' if halo2 else 'structure', staged.relative_to(export.data_dir)]
    options = dict(event_level=export.export_settings.event_level, force_tool=True)
    if halo2:
        settings = collect_lightprobe_settings(export, export.default_region)
        export._run_import_tool(command, **options)
        write_lightprobe_flags(bsp, export.tags_dir, settings)
    else:
        # Read the alias manifest beside the authored source, not the temporary copy.
        with shader_import_paths(export.tags_dir, [source], export.project_game) as expected:
            export._run_import_tool(command, **options)
            repair_shader_references(bsp, export.tags_dir, export.project_game, expected)


def _compile_reach(export, scratch, bsp):
    # Keep the public sidecar a prefab so Tags Only can repeat this conversion.
    # Only the temporary sidecar's outputs may point at a scenario.
    tree = ET.parse(export.data_dir / export.sidecar_path)
    asset = tree.find("./Asset[@Type='prefab']")
    content = tree.find("./Contents/Content[@Type='prefab']")
    if (asset is None or content is None or len(tree.findall('./Contents/Content')) != 1
            or content.find("./ContentObject[@Type='scenario_structure_bsp']/ContentNetwork") is None):
        raise ExportCancelled('Expected a single prefab with geometry. Run a full export first.')
    asset.set('Name', scratch.name)
    asset.set('Type', 'scenario')
    outputs = asset.find('OutputTagCollection')
    outputs.clear()
    scenario = str(scratch.relative_to(export.data_dir) / scratch.name)
    for kind in ('scenario_lightmap', 'structure_seams', 'scenario'):
        output = ET.SubElement(outputs, 'OutputTag', Type=kind)
        output.text = scenario + '_faux_lightmap' if kind == 'scenario_lightmap' else scenario
    content.set('Type', 'bsp')
    content.set('Name', bsp.stem)
    for output in content.iter('OutputTag'):
        output.text = str(bsp.relative_to(export.tags_dir).with_suffix(''))
    sidecar = scratch / (scratch.name + '.sidecar.xml')
    tree.write(sidecar, encoding='utf-8', xml_declaration=True)
    failed, error = utils.run_tool_sidecar(
        ['import', sidecar.relative_to(export.data_dir), 'force'], export.export_settings.event_level,
        tool_patches=export._memory_tool_patches())
    if failed:
        raise ExportCancelled(error or 'Tool failed to import prefab structure')


def _prepare_bsp(export, bsp, destination):
    if not bsp.is_file():
        raise ExportCancelled(f'Tool did not create the expected prefab BSP: {bsp}')
    with TagDocument(bsp, tags_root=export.tags_dir, game=export.project_game, must_exist=True) as doc:
        root = doc.tag.root()
        if not len(doc.block(root, 'instanced geometry instances')):
            raise ExportCancelled('Prefab contains no instanced geometry')
        if export.project_game in {'halo3', 'halo3odst'}:
            for cluster in doc.block(root, 'clusters'):
                collision = cluster.field('collision instanced geometry').as_struct()
                shape = collision.field('cluster shape').as_struct()
                doc.set_reference(shape, 'structure bsp reference', destination)
        elif export.project_game == 'reach':
            # No imposter data is generated for the disposable scenario.
            doc.set_reference(root, 'instance imposters', None)


def build_prefab(export):
    """Isolate all Tool outputs, even when this folder also contains a real scenario."""
    folder = (export.tags_dir / export.asset_path_relative).resolve()
    name = export.asset_name
    if not folder.is_relative_to(export.tags_dir.resolve()) or name != Path(name).name:
        raise ExportCancelled('Invalid prefab export path')
    destination = folder / (name + BSP)
    wrapper = folder / (name + '.prefab')
    if destination.exists() and (not wrapper.is_file() or resolve_wrapper(wrapper, export.tags_dir) != destination):
        raise ExportCancelled(f'Refusing to overwrite an unrelated BSP: {destination}')
    print(f'--- Building prefab [{name}]', flush=True)
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='pf_', dir=export.asset_path) as temporary:
        scratch = Path(temporary)
        scratch_tags = folder / scratch.name
        scratch_tags.mkdir()
        try:
            bsp = scratch_tags / destination.name
            compile_structure = _compile_reach if export.project_game == 'reach' else _compile_ass
            compile_structure(export, scratch, bsp)
            _prepare_bsp(export, bsp, destination)
            # Both tags are on the same filesystem. Keep the previous BSP until
            # its new wrapper has also been published successfully.
            backup = scratch_tags / 'previous.bsp'
            if destination.exists():
                shutil.copyfile(destination, backup)
            bsp.replace(destination)
            try:
                write_wrapper(wrapper, destination, export.tags_dir)
            except BaseException:
                if backup.exists():
                    backup.replace(destination)
                else:
                    destination.unlink()
                raise
        finally:
            shutil.rmtree(scratch_tags)
    print(f'--- Wrote {wrapper}', flush=True)
