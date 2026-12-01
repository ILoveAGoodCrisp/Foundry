"""Write H2 instance authoring flags that ASS cannot encode in a name."""
from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument


def collect_lightprobe_settings(export, region):
    """Use the current gathered export scope, including in Tags Only mode."""
    settings = {}
    for ob, (props, bsp, permutation, _) in getattr(export, 'ob_halo_data', {}).items():
        if props.get('bungie_mesh_type') != 4 or bsp.casefold() != region.casefold():
            continue
        if export.limit_perms_to_selection and permutation not in export.selected_permutations:
            continue
        # The ASS name writer rebuilds policy prefixes from current properties.
        # Match the remaining name, not Blender's original prefixed spelling.
        name = ob.name.lstrip('%@$').lstrip('+-!?*>&^<|').casefold()
        if not name or name in settings:
            raise ExportCancelled(f'BSP [{region}]: ambiguous instance name [{ob.name}]')
        settings[name] = bool(props.get('bungie_mesh_poop_excluded_from_lightprobes', False))
    return settings


def write_lightprobe_flags(path, tags_root, settings):
    """Sync authored flags only; no template data or baked lighting is copied."""
    if not settings:
        return
    with TagDocument(path, tags_root=tags_root, game='halo2', must_exist=True) as tag:
        matches = {name: [] for name in settings}
        for row in tag.block(tag.tag.root(), 'instanced geometry instances'):
            name = str(tag.value(row, 'name')).casefold()
            if name in matches:
                matches[name].append(row)
        # Validate the whole batch before modifying any flags. Old or stale ASS
        # sources must not silently apply a setting to the wrong placement.
        for name, rows in matches.items():
            if len(rows) != 1:
                raise ExportCancelled(f'{path}: cannot uniquely match instance [{name}]; '
                                      'run a full export to rebuild the ASS source')
        for name, rows in matches.items():
            field = tag.required_field(rows[0], 'flags')
            enabled = settings[name]
            if field.get_flag('not in lightprobes') != enabled:
                field.set_flag('not in lightprobes', enabled)
                tag.tag_has_changes = True
