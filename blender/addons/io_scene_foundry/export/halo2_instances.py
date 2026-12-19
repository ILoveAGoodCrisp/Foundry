"""Write H2 instance authoring flags that ASS cannot encode in a name."""
from ..tags.backend import TagDocument


def collect_lightprobe_settings(export, region):
    """Use the current gathered export scope, including in Tags Only mode."""
    settings = {}
    ambiguous_names = set()
    for ob, (props, bsp, permutation, _) in getattr(export, 'ob_halo_data', {}).items():
        if props.get('bungie_mesh_type') != 4 or bsp.casefold() != region.casefold():
            continue
        if export.limit_perms_to_selection and permutation not in export.selected_permutations:
            continue
        # The ASS name writer rebuilds policy prefixes from current properties.
        # Tool normalizes the remaining name, replacing spaces and hyphens
        # with underscores while leaving periods and colons intact.
        name = ob.name.lstrip('%@$').lstrip('+-!?*>&^<|')
        name = name.casefold().replace(' ', '_').replace('-', '_')
        if not name:
            print(f'Warning: BSP [{region}]: instance [{ob.name}] has no Tool name. Skipping lightprobe flag update.')
            continue
        if name in ambiguous_names:
            continue
        if name in settings:
            del settings[name]
            ambiguous_names.add(name)
            print(f'Warning: BSP [{region}]: multiple instances have Tool name [{name}]. '
                  'Skipping their lightprobe flag updates.')
            continue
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
        # Skip missing or ambiguous placements while updating unique matches.
        for name, rows in matches.items():
            if len(rows) != 1:
                print(f'Warning: {path}: cannot uniquely match instance [{name}] ({len(rows)} compiled matches). '
                      'Skipping lightprobe flag update.')
                continue
            field = tag.required_field(rows[0], 'flags')
            enabled = settings[name]
            if field.get_flag('not in lightprobes') != enabled:
                field.set_flag('not in lightprobes', enabled)
                tag.tag_has_changes = True
