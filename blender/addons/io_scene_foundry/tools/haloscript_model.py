"""Session-only model preview controls for the HaloScript sidebar."""
from pathlib import Path
import textwrap

import bpy

from .. import reach_model, utils

_loaded = None
_items_cache = {}
_type_items = [(name, name.replace('_', ' ').title(), '', 0, index + 1)
               for index, name in enumerate(reach_model.OBJECT_TYPES)]
_none = [('NONE', 'None available', '', 0, 0)]
_mode_items = [('DEFAULT', 'Default Appearance', 'Use the object tag default', 0, 0),
               ('VARIANT', 'Variant', 'Choose a model variant', 0, 1),
               ('PERMUTATIONS', 'Permutations', 'Choose a permutation for each selected region', 0, 2)]


def _game():
    project = utils.get_project()
    return project.game if project else None


def _modes(self, context):
    allowed = reach_model.drop_modes(_game()) if _game() in reach_model.SUPPORTED_GAMES else ()
    return [item for item in _mode_items if item[0] in allowed] or _mode_items[:1]


def _get_mode(self):
    value = self.get('_drop_mode', 0)
    return value if any(item[4] == value for item in _modes(self, None)) else 0


def _set_mode(self, value):
    self['_drop_mode'] = value


def _types(self, context):
    scene = utils.get_scene_props()
    allowed = reach_model.object_types(_game())
    return [item for item in _type_items if item[0] in allowed and getattr(scene, 'output_' + item[0], False)] or _none


def _get_type(self):
    available = _types(self, bpy.context)
    selected = self.get('_object_type', available[0][4])
    return selected if any(item[4] == selected for item in available) else available[0][4]


def _set_type(self, value):
    self['_object_type'] = value


def _names(kind, values):
    names = tuple(item.name for item in values)
    return _items_cache.setdefault((kind, names),
        [(name, name, '', 0, index) for index, name in enumerate(names)] or _none)


def _variants(self, context):
    return _names('variant', self.variants)


def _permutations(self, context):
    return _names('permutation', self.options)


class NWO_HaloScriptName(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_HaloScriptRegion(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    options: bpy.props.CollectionProperty(type=NWO_HaloScriptName, options={'SKIP_SAVE'})
    permutation: bpy.props.EnumProperty(name='Permutation', items=_permutations, options={'SKIP_SAVE'})
    use_permutation: bpy.props.BoolProperty(name='Override this region', options={'SKIP_SAVE'})
    damage: bpy.props.BoolProperty(name='Damage this region', options={'SKIP_SAVE'})


class NWO_HaloScriptModelProperties(bpy.types.PropertyGroup):
    object_type: bpy.props.EnumProperty(name='Object Type', items=_types, get=_get_type,
                                        set=_set_type, options={'SKIP_SAVE'})
    use_override: bpy.props.BoolProperty(name='Override Object Tag', options={'SKIP_SAVE'},
        description='Choose another object tag instead of the current model asset')
    tag_override: bpy.props.StringProperty(name='Object Tag', options={'SKIP_SAVE'},
        description='A relative tag path or an absolute path inside this project tags folder')
    mode: bpy.props.EnumProperty(name='Drop With', options={'SKIP_SAVE'}, items=_modes,
                                 get=_get_mode, set=_set_mode)
    variants: bpy.props.CollectionProperty(type=NWO_HaloScriptName, options={'SKIP_SAVE'})
    variant: bpy.props.EnumProperty(name='Variant', items=_variants, options={'SKIP_SAVE'})
    regions: bpy.props.CollectionProperty(type=NWO_HaloScriptRegion, options={'SKIP_SAVE'})
    damage_amount: bpy.props.FloatProperty(name='Damage', default=100, min=0.001,
        soft_max=1000, precision=3, options={'SKIP_SAVE'},
        description='Amount applied separately to each selected model region')
    damage_scope: bpy.props.EnumProperty(name='Apply To', options={'SKIP_SAVE'}, items=(
        ('ALL', 'All Regions', 'Apply the damage amount separately to every model region'),
        ('REGIONS', 'Selected Regions', 'Apply the damage amount to each selected region')))


def _source(context):
    props = context.window_manager.nwo_haloscript.model
    project = utils.get_project()
    if not project or project.game not in reach_model.SUPPORTED_GAMES:
        raise ValueError('Select a project with a HaloScript connection')
    root = utils.get_tags_path()
    scene = utils.get_scene_props()
    if props.use_override or scene.asset_type != 'model':
        if not props.tag_override.strip():
            raise ValueError('Choose an object tag to override the asset')
        source = props.tag_override
    else:
        if not scene.sidecar_path:
            raise ValueError('Open a model asset or enable Override Object Tag')
        kind = props.object_type
        if kind not in reach_model.object_types(project.game):
            raise ValueError('Select an object output tag in the asset settings')
        directory, name = utils.get_asset_info()
        source = Path(utils.relative_path(directory)) / f'{name}.{kind}'
    full = (Path(root) / str(source).strip().strip('"')).resolve()
    try:
        stamp = full.stat().st_mtime_ns
    except OSError:
        stamp = None
    return root, source, (str(Path(root).resolve()), str(full), stamp, project.game)


def sync(context, force=False):
    """Refresh transient UI choices on the main-thread timer, never on file load."""
    global _loaded
    try:
        root, source, key = _source(context)
    except (OSError, ValueError, AttributeError) as exc:
        _loaded = (None, None, str(exc))
        return
    if not force and _loaded and _loaded[0] == key:
        return
    try:
        info = reach_model.read_model_info(root, source, game=key[3])
    except Exception as exc:
        _loaded = (key, None, str(exc))
        return
    props = context.window_manager.nwo_haloscript.model
    same_tag = bool(_loaded and _loaded[1] and _loaded[0][:2] == key[:2] and _loaded[0][3] == key[3])
    old_variant = props.variant if same_tag and props.variants else ''
    old_regions = {r.name: (r.use_permutation, r.permutation, r.damage) for r in props.regions} if same_tag else {}
    props.variants.clear()
    for name in info.variants:
        props.variants.add().name = name
    if info.variants:
        props.variant = (old_variant if old_variant in info.variants else
                         info.default_variant if info.default_variant in info.variants else info.variants[0])
    props.regions.clear()
    for name, permutations in info.regions.items():
        row = props.regions.add()
        row.name = name
        for permutation in permutations:
            row.options.add().name = permutation
        enabled, selected, damage = old_regions.get(name, (False, '', False))
        row.use_permutation = enabled and selected in permutations
        row.damage = damage
        if permutations:
            row.permutation = selected if selected in permutations else permutations[0]
    _loaded = (key, info, '')


def info_for(context):
    _, _, key = _source(context)
    if not _loaded or _loaded[0] != key or _loaded[1] is None:
        raise ValueError(_loaded[2] if _loaded and _loaded[0] == key else 'Refresh tag options first')
    return _loaded[1]


def start(context, session, action):
    sync(context, force=True)
    info = info_for(context)
    props = context.window_manager.nwo_haloscript.model
    permutations = [(row.name, row.permutation) for row in props.regions if row.use_permutation]
    if action == 'DROP':
        return reach_model.drop(session, info, mode=props.mode, variant=props.variant, permutations=permutations)
    regions = list(info.regions) if props.damage_scope == 'ALL' else [row.name for row in props.regions if row.damage]
    return reach_model.change(session, info, action, variant=props.variant,
                              permutations=permutations, regions=regions, amount=props.damage_amount)


class NWO_OT_HaloScriptRefreshModel(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_refresh_model'
    bl_label = 'Refresh Tag Options'
    bl_description = 'Read current variants and region permutations from the object and model tags'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        sync(context, force=True)
        if _loaded and _loaded[2]:
            self.report({'ERROR'}, _loaded[2])
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_HaloScriptBrowseModel(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_browse_model'
    bl_label = 'Choose Object Tag'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=';'.join('*.' + t for t in reach_model.OBJECT_TYPES), options={'HIDDEN'})

    def invoke(self, context, event):
        self.filter_glob = ';'.join('*.' + kind for kind in reach_model.object_types(_game()))
        self.filepath = str(Path(utils.get_tags_path())) + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            relative = reach_model.object_tag(utils.get_tags_path(), self.filepath, _game())
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props = context.window_manager.nwo_haloscript.model
        props.tag_override = relative
        props.use_override = True
        sync(context, force=True)
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    props = context.window_manager.nwo_haloscript.model
    is_model = utils.get_scene_props().asset_type == 'model'
    if is_model:
        layout.prop(props, 'use_override')
    if props.use_override or not is_model:
        row = layout.row(align=True)
        row.prop(props, 'tag_override', text='')
        row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM').list_type = 'haloscript_object'
        row.operator('nwo.haloscript_browse_model', text='', icon='FILE_FOLDER')
    else:
        layout.prop(props, 'object_type')
    layout.operator('nwo.haloscript_refresh_model', icon='FILE_REFRESH')
    try:
        info = info_for(context)
    except (OSError, ValueError) as exc:
        for line in textwrap.wrap(str(exc), 42):
            layout.label(text=line)
        return
    layout.label(text=Path(info.tag).name, icon='FILE_3D')
    layout.prop(props, 'mode')
    if props.mode == 'VARIANT':
        layout.prop(props, 'variant')
    elif props.mode == 'PERMUTATIONS':
        for region in props.regions:
            row = layout.row(align=True)
            row.prop(region, 'use_permutation', text=region.name)
            choice = row.row(align=True)
            choice.enabled = region.use_permutation
            choice.prop(region, 'permutation', text='')
        if not props.regions:
            layout.label(text='This object has no model regions')
    ready = session is not None and session.info().state == 'connected' and not busy
    row = layout.row()
    row.enabled = ready
    row.operator('nwo.haloscript_model_action', text='Drop Object', icon='IMPORT').action = 'DROP'
    if info.game != 'reach':
        return
    target = getattr(session, 'model_target', None)
    matches = target is not None and target.tag.casefold() == info.tag.casefold()
    if props.mode in {'VARIANT', 'PERMUTATIONS'}:
        row = layout.row()
        row.enabled = ready and matches
        row.operator('nwo.haloscript_model_action', text='Apply to Dropped Object').action = props.mode
    damage = layout.box()
    damage.label(text='Damage Dropped Object')
    damage.prop(props, 'damage_amount')
    damage.prop(props, 'damage_scope')
    if props.damage_scope == 'REGIONS':
        for region in props.regions:
            damage.prop(region, 'damage', text=region.name)
        if not props.regions:
            damage.label(text='This object has no model regions')
    row = damage.row()
    row.enabled = ready and matches and bool(props.regions) and (
        props.damage_scope == 'ALL' or any(region.damage for region in props.regions))
    row.operator('nwo.haloscript_model_action', text='Apply Damage', icon='MOD_EXPLODE').action = 'DAMAGE'
    damage.label(text='Target: last panel drop in the selected tool' if matches else 'Drop this tag in the selected tool first')


def clear():
    global _loaded
    _loaded = None
    _items_cache.clear()


property_classes = (NWO_HaloScriptName, NWO_HaloScriptRegion, NWO_HaloScriptModelProperties)
operator_classes = (NWO_OT_HaloScriptRefreshModel, NWO_OT_HaloScriptBrowseModel)
