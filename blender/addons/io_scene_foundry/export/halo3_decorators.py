"""Compile H3/ODST decorator instances from ASS, with explicit template seeding."""
from pathlib import Path

from ..exceptions import ExportCancelled
from ..legacy.ass_format import ASS
from ..legacy.writers import VERSIONS
from ..tags.backend import TagDocument
from .halo3_shader_paths import shader_import_paths


def validate_source(source, game):
    try:
        asset = ASS.from_file(source)
        if asset.version != VERSIONS[game][1]:
            raise ValueError(f'expected ASS version {VERSIONS[game][1]}')
        instances = [item for item in asset.instances if item.geometry >= 0]
        names = [item.name for item in instances]
        if not names or len(set(name.casefold() for name in names)) != len(names):
            raise ValueError('decorator instances must have unique names and nonempty geometry')
        for item in instances:
            mesh = asset.geometries[item.geometry]
            if not item.name.startswith('%') or mesh.kind != 'MESH' or not mesh.triangles:
                raise ValueError(f'{item.name}: expected a named decorator mesh')
            if item.parent < 0 or asset.instances[item.parent].name != 'b_node':
                raise ValueError(f'{item.name}: decorator meshes must be children of b_node')
        return names
    except (OSError, ValueError, IndexError) as error:
        raise ExportCancelled(f'Cannot import decorator ASS {source}: {error}') from error


def validate_render(path, tags_root, game, expected):
    try:
        with TagDocument(path, tags_root=tags_root, game=game, must_exist=True) as tag:
            names = [str(tag.value(row, 'name')) for row in tag.block(tag.tag.root(), 'instance placements')]
            # Tool lowercases ASS instance names when compiling string IDs.
            # Keep its placement order/names for linking and type mesh indices.
            if sorted(name.casefold() for name in names) != sorted(name.casefold() for name in expected):
                raise ValueError('compiled decorator instance names do not match the ASS source: '
                                 f'expected {expected!r}, got {names!r}')
            index = int(tag.value(tag.tag.root(), 'instance mesh index'))
            geometry = tag.required_field(tag.tag.root(), 'render geometry').as_struct()
            meshes = tag.block(geometry, 'meshes')
            if not 0 <= index < len(meshes):
                raise ValueError('missing compiled decorator mesh')
            parts = tag.block(meshes[index], 'subparts')
            decoded = tag.tag.render_model_meshes()
            if (len(parts) != len(names) or any(int(tag.value(part, 'index count')) < 3 for part in parts)
                    or index >= len(decoded) or not decoded[index]['positions'] or not decoded[index]['indices']):
                raise ValueError('empty or incomplete compiled decorator instances')
            return names
    except (OSError, ValueError, RuntimeError) as error:
        raise ExportCancelled(f'Tool did not produce the requested decorator geometry: {error}') from error


def restore_types(tag, original, names):
    """Keep authored type order and resolve meshes by name after recompilation."""
    indices = {name.casefold(): index for index, name in enumerate(names)}
    old_names = [str(tag.value(row, 'name')) for row in tag.block(original.root(), 'render model instance names')]
    types = tag.block(tag.tag.root(), 'decorator types')
    types.clear()
    old_keys = {name.casefold() for name in old_names}
    for source in tag.block(original.root(), 'decorator types'):
        index = int(tag.value(source, 'mesh'))
        if index < -1 or index >= len(old_names):
            raise ExportCancelled('Decorator type has an invalid source mesh index')
        name = old_names[index].casefold() if 0 <= index < len(old_names) else None
        if index != -1 and name not in indices:
            continue
        row = types[types.add()]
        for field in source.fields():
            if field.type_name not in {'pad', 'skip', 'explanation', 'custom', 'terminator'}:
                tag.required_field(row, field.name).copy_value_from(field)
        tag.required_field(row, 'mesh').set(indices[name] if index != -1 else -1)
    for index, name in enumerate(names):
        # An existing mesh can intentionally have no decorator type. Only
        # geometry newly added to the set receives a new default type.
        if name.casefold() in old_keys:
            continue
        row = types[types.add()]
        tag.required_field(row, 'index').set(-1)
        tag.required_field(row, 'mesh').set(index)
        for field in ('scale min', 'scale max'):
            tag.required_field(row, field).set(1.)
        for field in ('color 0', 'color 1', 'color 2'):
            tag.required_field(row, field).set(tag.api.RealRgbColor(1., 1., 1.))
    tag.tag_has_changes = True


def compile_decorators(export):
    directory = Path(export.asset_path, 'render')
    sources = sorted(path for path in directory.glob('*') if path.suffix.lower() in {'.ass', '.jms'})
    source = directory / (export.asset_name + '.ass')
    if sources != [source]:
        raise ExportCancelled('Halo 3 decorators need one ASS source; run a Full Export to rebuild the render folder')
    expected = validate_source(source, export.target_game)
    base = Path(export.tags_dir, export.asset_path_relative, export.asset_name)
    destination, model = base.with_suffix('.decorator_set'), base.with_suffix('.render_model')
    backups = {path: path.read_bytes() if path.is_file() else None for path in (destination, model)}
    template = export.scene_settings.template_decorator_set.strip()
    seed = None
    if backups[destination] is None and template:
        template_path = Path(export.tags_dir, template)
        if template_path.suffix.lower() != '.decorator_set':
            raise ExportCancelled(f'Expected a decorator set template: {template}')
        with TagDocument(template_path, tags_root=export.tags_dir, game=export.target_game, must_exist=True):
            seed = template_path.read_bytes()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if seed is not None:
            destination.write_bytes(seed)
        with TagDocument(destination, tags_root=export.tags_dir, game=export.target_game) as tag:
            original = tag.api.TagFile.read_from_bytes(tag.tag.write_to_bytes())
            # Require the linker to produce its reference and names this time,
            # even when Tool reports success without doing any work.
            tag.set_reference(tag.tag.root(), 'render model', None)
            tag.block(tag.tag.root(), 'render model instance names').clear()
            tag.block(tag.tag.root(), 'decorator types').clear()
            tag.tag_has_changes = True
        # Never reuse compiled geometry or lighting from a template/old output.
        model.unlink(missing_ok=True)
        with shader_import_paths(export.tags_dir, [source], export.target_game):
            export._run_import_tool(['render-decorators', export.asset_path_relative],
                                    event_level=export.export_settings.event_level)
        names = validate_render(model, export.tags_dir, export.target_game, expected)
        relative = str(Path(export.asset_path_relative, export.asset_name))
        export._run_import_tool(['decorator-set-link-render-model', relative, relative],
                                event_level=export.export_settings.event_level)
        with TagDocument(destination, tags_root=export.tags_dir, game=export.target_game, must_exist=True) as tag:
            reference = tag.reference(tag.tag.root(), 'render model')
            linked_names = [str(tag.value(row, 'name')) for row in tag.block(tag.tag.root(), 'render model instance names')]
            if reference is None or Path(reference.Filename).resolve() != model.resolve() or linked_names != names:
                raise ExportCancelled('Tool did not link the decorator set to the compiled render instances')
            restore_types(tag, original, names)
    except BaseException:
        for path, data in backups.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        raise
    print(f'--- Wrote {destination}')
