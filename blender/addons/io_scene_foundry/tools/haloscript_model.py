"""Session-only model preview controls for the HaloScript sidebar."""
from pathlib import Path
import textwrap

import bpy

from ..game import object_debug, reach_model
from .. import utils
from ..file_browser import tag_file_filter
from . import haloscript_toggle

_loaded = None
_items_cache = {}
_type_items = [(name, name.replace('_', ' ').title(), '', 0, index + 1)
               for index, name in enumerate(reach_model.OBJECT_TYPES)]
_none = [('NONE', 'None available', '', 0, 0)]
_no_variants = [('NONE', 'None', 'This model has no variants', 0, 0)]
_damage_scopes_regions = (('ALL', 'All Regions', 'Apply damage to each region', 0),
                          ('REGIONS', 'Selected Regions', 'Apply damage to the checked regions', 1))
_damage_scopes_sections = (('ALL', 'All Sections', 'Apply damage to each damage section', 0),
                           ('REGIONS', 'Selected Sections', 'Apply damage to the checked damage sections', 1))
_mode_items = [('VARIANT', 'Variant', 'Choose a model variant', 0, 1),
               ('PERMUTATIONS', 'Permutations', 'Choose a permutation for each selected region', 0, 2)]


def _game():
    project = utils.get_project()
    return project.game if project else None


def _modes(self, context):
    allowed = reach_model.drop_modes(_game()) if _game() in reach_model.SUPPORTED_GAMES else ()
    return [item for item in _mode_items if item[0] in allowed] or _mode_items[:1]


def _get_mode(self):
    value = self.get('_drop_mode', 1)
    return value if any(item[4] == value for item in _modes(self, None)) else 1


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
    return _names('variant', self.variants) if self.variants else _no_variants


def _permutations(self, context):
    return _names('permutation', self.options)


def _damage_scopes(self, context):
    return _damage_scopes_sections if _game() in reach_model.SECTION_DAMAGE_GAMES else _damage_scopes_regions


def _state_regions(self, context):
    names = tuple(row.name for row in self.regions)
    return _items_cache.setdefault(('state_region', names),
        [('ALL', 'All Regions', 'Apply this state to every region', 0, 0)] +
        [('REGION:' + name, name, '', 0, index + 1) for index, name in enumerate(names)])


def _debug_scope_changed(self, context):
    if context is None or context.window is None:
        return
    from . import haloscript
    from .game_view import gameplay_preview
    try:
        session = haloscript._selected(context)
    except (OSError, ValueError):
        return
    if (session.protocol.game in object_debug.TRACKED_GAMES
            and not gameplay_preview(session)
            and bpy.ops.nwo.haloscript_object_debug.poll()):
        bpy.ops.nwo.haloscript_object_debug(action='FILTER')


class NWO_HaloScriptName(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})


class NWO_HaloScriptRegion(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    options: bpy.props.CollectionProperty(type=NWO_HaloScriptName, options={'SKIP_SAVE'})
    permutation: bpy.props.EnumProperty(name='Permutation', items=_permutations, options={'SKIP_SAVE'})
    use_permutation: bpy.props.BoolProperty(name='Override this region', default=True, options={'SKIP_SAVE'})
    damage: bpy.props.BoolProperty(name='Damage this region', options={'SKIP_SAVE'})


class NWO_HaloScriptDamageSection(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    damage: bpy.props.BoolProperty(name='Damage this section', options={'SKIP_SAVE'})


class NWO_HaloScriptModelProperties(bpy.types.PropertyGroup):
    wake_physics: bpy.props.BoolProperty(name='Wake Physics on Deselect', default=False, options={'SKIP_SAVE'},
        description='Wake a moved linked object only after its marker is deselected in Blender, then follow game physics')
    animation_expanded: bpy.props.BoolProperty(name='Game Animation', default=False, options={'SKIP_SAVE'})
    debug_only_dropped: bpy.props.BoolProperty(name='Only Last Dropped Object', default=True,
        update=_debug_scope_changed, options={'SKIP_SAVE'},
        description='Limit overlays to the last object dropped from this panel in the selected tool; changing this applies the filter immediately')
    object_type: bpy.props.EnumProperty(name='Object Type', items=_types, get=_get_type,
                                        set=_set_type, options={'SKIP_SAVE'})
    tag_override: bpy.props.StringProperty(name='Object Tag', options={'SKIP_SAVE'},
        description='A relative tag path or an absolute path inside this project tags folder')
    mode: bpy.props.EnumProperty(name='Drop As', options={'SKIP_SAVE'}, items=_modes,
                                 get=_get_mode, set=_set_mode)
    import_marker: bpy.props.BoolProperty(name='Import Linked Marker', default=False, options={'SKIP_SAVE'},
        description='Create a Blender marker and sync position, rotation and uniform scale in both directions. Requires a supported TagTest launched through Foundry')
    import_geometry: bpy.props.BoolProperty(name='Import Geometry', default=True, options={'SKIP_SAVE'},
        description='Import the render mesh for new linked drops. Disable for faster marker-only editing in Game View')
    variants: bpy.props.CollectionProperty(type=NWO_HaloScriptName, options={'SKIP_SAVE'})
    variant: bpy.props.EnumProperty(name='Variant', items=_variants, options={'SKIP_SAVE'})
    regions: bpy.props.CollectionProperty(type=NWO_HaloScriptRegion, options={'SKIP_SAVE'})
    damage_sections: bpy.props.CollectionProperty(type=NWO_HaloScriptDamageSection, options={'SKIP_SAVE'})
    damage_amount: bpy.props.FloatProperty(name='Damage', default=100, min=0.001,
        soft_max=1000, precision=3, options={'SKIP_SAVE'},
        description='Amount applied separately to each selected region or damage section')
    damage_percentage: bpy.props.FloatProperty(name='Damage (%)', default=100, min=0.001,
        max=100, precision=3, options={'SKIP_SAVE'},
        description='Percentage of damage applied to each selected model damage section; 100 triggers its full damage responses')
    damage_scope: bpy.props.EnumProperty(name='Apply To', options={'SKIP_SAVE'}, items=_damage_scopes)
    state_region: bpy.props.EnumProperty(name='Region', items=_state_regions, options={'SKIP_SAVE'})
    region_state: bpy.props.EnumProperty(name='State', default='default', options={'SKIP_SAVE'},
        items=[(name, name.title(), '', index) for index, name in enumerate(reach_model.MODEL_STATES)])
    model_state_property: bpy.props.EnumProperty(name='Property', default='blurred', options={'SKIP_SAVE'},
        items=[(name, name.title(), '', index) for index, name in enumerate(reach_model.MODEL_PROPERTIES)])
    model_state_property_enabled: bpy.props.BoolProperty(name='Enabled', default=True, options={'SKIP_SAVE'},
        description='Value to apply to the selected model-state property')


def selected_object_type(context, session=None):
    """Resolve the panel object type without reading tags or querying the tool."""
    source = context.window_manager.nwo_haloscript.model.tag_override.strip().strip('"')
    if not source:
        target = getattr(session, 'model_target', None)
        source = target.tag if target is not None else ''
    return Path(source).suffix.lower()[1:]


def asset_tag(context, object_type=None):
    props = context.window_manager.nwo_haloscript.model
    project = utils.get_project()
    if not project or project.game not in reach_model.SUPPORTED_GAMES:
        raise ValueError('Select a project with a HaloScript connection')
    scene = utils.get_scene_props()
    if scene.asset_type != 'model' or not scene.sidecar_path:
        raise ValueError('Open a model asset to use its object tag')
    kind = props.object_type if object_type is None else object_type
    if kind == 'NONE' or kind not in {item[0] for item in _types(props, context)}:
        raise ValueError('Select an object output tag in the asset settings')
    directory, name = utils.get_asset_info()
    return (Path(utils.relative_path(directory)) / f'{name}.{kind}').as_posix()


def _source(context):
    props = context.window_manager.nwo_haloscript.model
    project = utils.get_project()
    if not project or project.game not in reach_model.SUPPORTED_GAMES:
        raise ValueError('Select a project with a HaloScript connection')
    if not props.tag_override.strip():
        raise ValueError('Choose an object tag or use the current model asset')
    root = utils.get_tags_path()
    source = props.tag_override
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
    old_state_region = props.state_region if same_tag else 'ALL'
    old_regions = {r.name: (r.use_permutation, r.permutation, r.damage) for r in props.regions} if same_tag else {}
    old_sections = {row.name: row.damage for row in props.damage_sections} if same_tag else {}
    props.variants.clear()
    for name in info.variants:
        props.variants.add().name = name
    if info.variants:
        props.variant = (old_variant if old_variant in info.variants else
                         info.default_variant if info.default_variant in info.variants else info.variants[0])
    else:
        props.variant = 'NONE'
    props.regions.clear()
    for name, permutations in info.regions.items():
        row = props.regions.add()
        row.name = name
        for permutation in permutations:
            row.options.add().name = permutation
        enabled, selected, damage = old_regions.get(name, (True, '', False))
        row.use_permutation = enabled
        row.damage = damage
        if permutations:
            row.permutation = selected if selected in permutations else permutations[0]
    props.state_region = old_state_region if old_state_region in {item[0] for item in _state_regions(props, context)} else 'ALL'
    props.damage_sections.clear()
    for name in info.damage_sections:
        row = props.damage_sections.add()
        row.name, row.damage = name, old_sections.get(name, False)
    _loaded = (key, info, '')


def info_for(context):
    _, _, key = _source(context)
    if not _loaded or _loaded[0] != key or _loaded[1] is None:
        raise ValueError(_loaded[2] if _loaded and _loaded[0] == key else 'Refresh tag options first')
    return _loaded[1]


def start(context, session, action):
    from .game_view import gameplay_preview
    if gameplay_preview(session):
        raise ValueError('TagTest Live View is gameplay-only in this build')
    props = context.window_manager.nwo_haloscript.model
    # Capture before refreshing: a removed region must fail validation rather
    # than silently broadening the clicked action to all regions.
    state_region = props.state_region
    if action == 'REGION_STATE' and state_region != 'ALL' and not state_region.startswith('REGION:'):
        raise ValueError('Select a region or All Regions')
    sync(context, force=True)
    info = info_for(context)
    permutations = [(row.name, row.permutation) for row in props.regions if row.use_permutation and row.options]
    if action == 'DROP':
        mode = 'DEFAULT' if props.mode == 'VARIANT' and not info.variants else props.mode
        return reach_model.drop(session, info, mode=mode, variant=props.variant, permutations=permutations,
                                import_marker=props.import_marker)
    choices = props.damage_sections if info.game in reach_model.SECTION_DAMAGE_GAMES else props.regions
    regions = list(info.damage_names) if props.damage_scope == 'ALL' else [row.name for row in choices if row.damage]
    return reach_model.change(session, info, action, variant=props.variant,
                                capture_appearance=action in {'VARIANT', 'PERMUTATIONS'},
                                permutations=permutations, regions=regions,
                                state_region='' if state_region == 'ALL' else state_region.removeprefix('REGION:'),
                                state=props.region_state, model_property=props.model_state_property,
                                property_enabled=props.model_state_property_enabled,
                                amount=props.damage_percentage if info.game in reach_model.SECTION_DAMAGE_GAMES else props.damage_amount)


def debug_only_dropped(context, session):
    from .game_view import gameplay_preview
    return (session.protocol.game in object_debug.TRACKED_GAMES and not gameplay_preview(session)
            and context.window_manager.nwo_haloscript.model.debug_only_dropped)


def start_debug(context, session, action):
    return object_debug.start(session, action, only_dropped=debug_only_dropped(context, session))


def debug_menu(layout, context, group):
    from . import haloscript
    try:
        session = haloscript._selected(context)
    except (OSError, ValueError):
        layout.label(text='Select a launched tool')
        return
    for action, option in object_debug.OPTIONS.items():
        if option.group == group and object_debug.available(session.protocol.game, action):
            haloscript_toggle.draw(layout, context, 'OBJECT:' + action, option.label, session)


class NWO_MT_HaloScriptObjectDebugGeometry(bpy.types.Menu):
    bl_label = 'Geometry'
    bl_description = 'Show render models, origins and object bounds'

    def draw(self, context):
        debug_menu(self.layout, context, 'GEOMETRY')


class NWO_MT_HaloScriptObjectDebugPhysics(bpy.types.Menu):
    bl_label = 'Physics'
    bl_description = 'Show contact points, constraints and other physics details'

    def draw(self, context):
        debug_menu(self.layout, context, 'PHYSICS')


class NWO_MT_HaloScriptObjectDebugAnimation(bpy.types.Menu):
    bl_label = 'Animation'
    bl_description = 'Show skeletons, active nodes and animation timing'

    def draw(self, context):
        debug_menu(self.layout, context, 'ANIMATION')


class NWO_MT_HaloScriptObjectDebugIdentity(bpy.types.Menu):
    bl_label = 'Names'
    bl_description = 'Show object names, indices and function values'

    def draw(self, context):
        debug_menu(self.layout, context, 'IDENTITY')


class NWO_MT_HaloScriptObjectDebugUnits(bpy.types.Menu):
    bl_label = 'Units'
    bl_description = 'Inspect unit seats, aiming, cameras and movement'

    def draw(self, context):
        debug_menu(self.layout, context, 'UNITS')


class NWO_MT_HaloScriptObjectDebugVehicles(bpy.types.Menu):
    bl_label = 'Vehicles'
    bl_description = 'Inspect vehicle physics, engines and suspension'

    def draw(self, context):
        debug_menu(self.layout, context, 'VEHICLES')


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
    bl_description = 'Browse the project’s tags folder for an object'
    bl_options = {'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default=tag_file_filter(*reach_model.OBJECT_TYPES), options={'HIDDEN'})

    def invoke(self, context, event):
        self.filter_glob = tag_file_filter(*reach_model.object_types(_game()))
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
        if _game() != 'halo1':
            sync(context, force=True)
        return {'FINISHED'}


class NWO_OT_HaloScriptModelUseAsset(bpy.types.Operator):
    bl_idname = 'nwo.haloscript_model_use_asset'
    bl_label = 'Use Current Asset Tag'
    bl_description = 'Use the current model asset tag; choose an object type when the asset has multiple outputs'
    bl_options = {'INTERNAL'}
    bl_property = 'object_type'
    object_type: bpy.props.EnumProperty(name='Object Type', items=_types, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        try:
            return bool(asset_tag(context))
        except (OSError, ValueError, AttributeError):
            return False

    def invoke(self, context, event):
        self.object_type = context.window_manager.nwo_haloscript.model.object_type
        if len(_types(self, context)) == 1:
            return self.execute(context)
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        props = context.window_manager.nwo_haloscript.model
        kind = self.object_type if self.properties.is_property_set('object_type') else props.object_type
        try:
            source = asset_tag(context, kind)
        except (OSError, ValueError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        props.object_type = kind
        props.tag_override = source
        sync(context, force=True)
        return {'FINISHED'}


def draw(layout, context, session, busy=False):
    from . import game_view, haloscript_dropped
    if game_view.gameplay_preview(session):
        return
    props = context.window_manager.nwo_haloscript.model
    box = layout.box()
    header = box.row(align=True)
    header.label(text='Object Tag')
    header.operator_context = 'INVOKE_DEFAULT'
    header.operator('nwo.haloscript_model_use_asset', text='', icon='OUTLINER_OB_MESH')
    header.operator('nwo.haloscript_refresh_model', text='', icon='FILE_REFRESH')
    box = box.column(align=True)
    row = box.row(align=True)
    row.prop(props, 'tag_override', text='')
    row.operator('nwo.get_tags_list', text='', icon='VIEWZOOM').list_type = 'haloscript_object'
    row.operator('nwo.haloscript_browse_model', text='', icon='FILE_FOLDER')
    try:
        info = info_for(context)
    except (OSError, ValueError) as exc:
        if props.tag_override.strip():
            for line in textwrap.wrap(str(exc), 32):
                box.label(text=line)
        haloscript_dropped.draw(box, context, session, busy)
        return
    box.prop(props, 'mode')
    if props.mode == 'VARIANT':
        box.prop(props, 'variant')
    elif props.mode == 'PERMUTATIONS':
        for region in props.regions:
            row = box.row(align=True)
            row.prop(region, 'use_permutation', text=region.name)
            choice = row.row(align=True)
            choice.enabled = region.use_permutation
            choice.prop(region, 'permutation', text='')
        if not props.regions:
            box.label(text='This object has no model regions')
    ready = session is not None and session.info().state == 'connected' and not busy
    haloscript_dropped.draw(box, context, session, busy)
    row = box.row()
    row.enabled = ready
    row.operator('nwo.haloscript_model_action', text='Drop Object', icon='IMPORT').action = 'DROP'
    target = getattr(session, 'model_target', None)
    matches = target is not None and target.tag.casefold() == info.tag.casefold()
    if props.mode in {'VARIANT', 'PERMUTATIONS'} and not (info.game == 'halo2' and props.mode == 'VARIANT'):
        row = box.row()
        row.enabled = ready and matches and (props.mode != 'VARIANT' or bool(info.variants))
        row.operator('nwo.haloscript_model_action', text='Apply to Dropped Object').action = props.mode
    row = box.row()
    row.enabled = ready and matches
    row.operator('nwo.haloscript_model_action', text='Wake Physics').action = 'WAKE'
    if info.game in reach_model.REGION_STATE_GAMES:
        state = layout.box()
        state.label(text='Model State')
        state = state.column(align=True)
        state.prop(props, 'state_region')
        state.prop(props, 'region_state')
        row = state.row()
        row.enabled = ready and matches
        row.operator('nwo.haloscript_model_action', text='Set Region State').action = 'REGION_STATE'
        if info.game in reach_model.MODEL_PROPERTY_GAMES:
            state.separator()
            state.prop(props, 'model_state_property')
            state.prop(props, 'model_state_property_enabled')
            row = state.row()
            row.enabled = ready and matches
            row.operator('nwo.haloscript_model_action', text='Set Model Property').action = 'MODEL_PROPERTY'
    damage = layout.box()
    damage.label(text='Damage Dropped Object')
    damage = damage.column(align=True)
    section_damage = info.game in reach_model.SECTION_DAMAGE_GAMES
    damage.prop(props, 'damage_percentage' if section_damage else 'damage_amount')
    damage.prop(props, 'damage_scope')
    choices = props.damage_sections if section_damage else props.regions
    if props.damage_scope == 'REGIONS':
        for region in choices:
            damage.prop(region, 'damage', text=region.name)
    if not choices:
        damage.label(text='This model has no damage sections' if section_damage else 'This object has no model regions')
    row = damage.row()
    row.enabled = ready and matches and bool(choices) and (
        props.damage_scope == 'ALL' or any(region.damage for region in choices))
    row.operator('nwo.haloscript_model_action', text='Apply Damage', icon='MOD_EXPLODE').action = 'DAMAGE'


def draw_animation(layout, context, session):
    from .animation.play_game_animation import draw_animation_copy_settings

    props = context.window_manager.nwo_haloscript.model
    box = layout.box()
    expanded = props.animation_expanded
    box.prop(props, 'animation_expanded', text='Game Animation',
             icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False)
    if expanded:
        draw_animation_copy_settings(box, context, session)


def draw_debug(layout, context, session, busy=False):
    from .game_view import gameplay_preview
    props = context.window_manager.nwo_haloscript.model
    box = layout.box()
    box.label(text='Object Debug')
    box = box.column(align=True)
    project = utils.get_project()
    game = session.protocol.game if session is not None else project.game if project else None
    if game in object_debug.TRACKED_GAMES and not gameplay_preview(session):
        row = box.row(align=True)
        row.enabled = session is not None and session.info().state == 'connected' and not busy
        row.prop(props, 'debug_only_dropped')
        row.operator('nwo.haloscript_object_debug', text='', icon='FILE_REFRESH').action = 'FILTER'
        target = getattr(session, 'model_target', None)
        if props.debug_only_dropped:
            box.label(text='Target: ' + Path(target.tag).name if target else 'Drop an object in the selected tool first')
    controls = box.column(align=True)
    controls.enabled = session is not None and session.info().state == 'connected' and not busy
    for action in ('MASTER', 'COLLISION', 'PHYSICS'):
        haloscript_toggle.draw(controls, context, 'OBJECT:' + action, object_debug.OPTIONS[action].label, session)
    grid = controls.grid_flow(columns=2, align=True)
    for menu in menu_classes:
        grid.menu(menu.__name__)


def clear():
    global _loaded
    _loaded = None
    _items_cache.clear()


property_classes = (NWO_HaloScriptName, NWO_HaloScriptRegion, NWO_HaloScriptDamageSection, NWO_HaloScriptModelProperties)
menu_classes = (NWO_MT_HaloScriptObjectDebugGeometry, NWO_MT_HaloScriptObjectDebugPhysics,
                NWO_MT_HaloScriptObjectDebugAnimation, NWO_MT_HaloScriptObjectDebugIdentity,
                NWO_MT_HaloScriptObjectDebugUnits, NWO_MT_HaloScriptObjectDebugVehicles)
operator_classes = (NWO_OT_HaloScriptRefreshModel, NWO_OT_HaloScriptBrowseModel, NWO_OT_HaloScriptModelUseAsset)
