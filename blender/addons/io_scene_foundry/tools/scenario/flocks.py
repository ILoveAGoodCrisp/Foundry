"""Flock settings and spatial source/destination markers in Halo Set Dressing."""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import bpy

from ...coordinate_system import CoordinateSystem
from ...file_browser import tag_file_filter
from ...tags import scenario_flocks as tags
from ..game_view_sapien_flocks import changed
from . import mission, save_history, workspaces


COLLECTION = 'foundry_flocks'
POINT = 'foundry_flock_marker'
FIELDS = ('definition', 'bsp', 'volume', 'volume_key', 'margin', 'production', 'scale', 'source_fade', 'destination_fade',
          'destroy_duration', 'creature', 'big_creature', 'count', 'enemy', 'enemy_distance')
REFERENCE_FIELDS = ('definition', 'creature', 'big_creature', 'bsp', 'volume', 'enemy')
PALETTE_LABELS = ('Flock Definitions', 'Ambient Creatures', 'Big Battle Creatures')
FAMILY_NAMES = {'sources': 'Source', 'destinations': 'Destination'}
_saved = {}
decode = lru_cache(maxsize=12)(tags.decode)


def flock_name_changed(self, context):
    if self.collection and self.collection.users == 2 and not self.collection.library:
        self.collection.name = self.name or 'Unnamed Flock'
    changed(self, context)


class NWO_FlockEntry(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    name: bpy.props.StringProperty(name='Name', maxlen=127, update=flock_name_changed)
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    flags: bpy.props.EnumProperty(name='Flags', items=tuple((flag, flag.capitalize(), '', 1 << i)
                                   for i, flag in enumerate(tags.FLAGS)), options={'ENUM_FLAG'}, update=changed)
    definition: bpy.props.IntProperty(default=-1, update=changed)
    bsp: bpy.props.IntProperty(default=-1, update=changed)
    volume: bpy.props.IntProperty(default=-1, update=changed)
    volume_key: bpy.props.StringProperty(options={'HIDDEN'}, update=changed)
    margin: bpy.props.FloatProperty(name='Ecology Margin', min=0., update=changed)
    source_fade: bpy.props.FloatProperty(name='Source Fade Radius', min=0., update=changed)
    destination_fade: bpy.props.FloatProperty(name='Destination Fade Radius', min=0., update=changed)
    destroy_duration: bpy.props.FloatProperty(name='Destroy Duration', min=0., update=changed)
    creature: bpy.props.IntProperty(default=-1, update=changed)
    big_creature: bpy.props.IntProperty(default=-1, update=changed)
    enemy: bpy.props.StringProperty(update=changed)
    enemy_distance: bpy.props.FloatProperty(name='Enemy Target Distance', min=0., update=changed)
    production: bpy.props.FloatVectorProperty(name='Boids per Second', size=2, min=0., update=changed)
    scale: bpy.props.FloatVectorProperty(name='Scale Range', size=2, min=0., update=changed)
    count: bpy.props.IntVectorProperty(name='Population Range', size=2, min=0, max=32767, update=changed)


def radius_changed(self, context):
    if isinstance(self.id_data, bpy.types.Object) and context.scene:
        cs = CoordinateSystem.from_scene(context.scene.nwo)
        self.id_data.empty_display_size = cs.distance(max(.15, self.radius), world_units=True)
    changed(self, context)


def marker_name_changed(self, context):
    if self.family in FAMILY_NAMES:
        self.id_data.name = f'{FAMILY_NAMES[self.family]} · {self.tag_name or self.order+1}'
    changed(self, context)


class NWO_FlockPoint(bpy.types.PropertyGroup):
    uid: bpy.props.StringProperty(options={'HIDDEN'})
    flock: bpy.props.StringProperty(options={'HIDDEN'})
    family: bpy.props.StringProperty(options={'HIDDEN'})
    order: bpy.props.IntProperty(options={'HIDDEN'})
    tag_name: bpy.props.StringProperty(name='Name', maxlen=127, update=marker_name_changed)
    radius: bpy.props.FloatProperty(name='Radius', min=0., update=radius_changed)
    ground: bpy.props.BoolProperty(name='Ground Source', update=changed)
    weight: bpy.props.FloatProperty(name='Production Weight', min=0., update=changed)
    kind: bpy.props.EnumProperty(name='Behaviour', items=tuple((name, name.title(), '') for name in tags.DESTINATIONS), update=changed)
    penetration: bpy.props.FloatProperty(name='Maximum Volume Penetration', min=0., update=changed)
    volume: bpy.props.IntProperty(default=-1, update=changed)
    volume_key: bpy.props.StringProperty(options={'HIDDEN'}, update=changed)


class NWO_FlockPalette(bpy.types.PropertyGroup):
    family: bpy.props.IntProperty()
    path: bpy.props.StringProperty()


class NWO_FlockDraft(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    tags_root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)
    scale: bpy.props.StringProperty()
    forward: bpy.props.StringProperty()
    rows: bpy.props.CollectionProperty(type=NWO_FlockEntry)
    palette: bpy.props.CollectionProperty(type=NWO_FlockPalette)
    index: bpy.props.IntProperty()
    details: bpy.props.BoolProperty(name='Advanced Settings')


def draft_for(scene):
    return getattr(scene, 'nwo_flock_draft', None)


def selected(draft):
    return draft.rows[draft.index] if draft and 0 <= draft.index < len(draft.rows) else None


def baseline(scene, draft):
    return _saved.get(save_history.key(scene, draft.source)) or decode(draft.baseline)


def palettes(draft):
    return tuple(tuple(entry.path for entry in draft.palette if entry.family == i) for i in range(len(tags.PALETTES)))


def set_palettes(draft, values):
    draft.palette.clear()
    for family, paths in enumerate(values):
        for path in paths:
            entry = draft.palette.add()
            entry.family, entry.path = family, path


def marker_pose(marker):
    return mission.tags.Row(marker.uid, 'FLAG', marker.name, marker.position, (*marker.facing, 0.))


def make_point(context, entry, family, marker, order):
    ob = bpy.data.objects.new(f'{FAMILY_NAMES[family]} · {marker.name or order+1}', None)
    entry.collection.objects.link(ob)
    ob[POINT] = entry.uid
    ob.nwo.export_this = False
    ob.rotation_mode = 'ZYX'
    ob.lock_scale = (True, True, True)
    forward = CoordinateSystem.from_scene(context.scene.nwo).forward
    ob.lock_rotation = (True, True, True) if family == 'destinations' else (forward.startswith('x'), forward.startswith('y'), False)
    ob.empty_display_type = 'ARROWS' if family == 'sources' else 'SPHERE'
    ob.matrix_world = mission.matrix(marker_pose(marker), context.scene)
    props = ob.nwo_flock_point
    props.uid, props.flock, props.family, props.order = marker.uid, entry.uid, family, order
    props.tag_name, props.radius = marker.name, marker.radius
    props.ground, props.weight = marker.ground, marker.weight
    props.kind, props.penetration, props.volume = marker.kind, marker.penetration, marker.volume
    props.volume_key = marker.volume_key
    return ob


def make_flock(context, draft, flock):
    entry = draft.rows.add()
    entry.uid, entry.name, entry.flags = flock.uid, flock.name, set(flock.flags)
    entry.collection = bpy.data.collections.new(flock.name or 'Unnamed Flock')
    draft.collection.children.link(entry.collection)
    for key in FIELDS:
        setattr(entry, key, getattr(flock, key))
    for family in FAMILY_NAMES:
        for index, marker in enumerate(getattr(flock, family)):
            make_point(context, entry, family, marker, index)
    return entry


def clear_flock(draft, entry):
    collection = entry.collection
    if collection is None:
        return
    owned = collection.users == 2 and not collection.library
    entry.collection = None
    if owned:
        for ob in tuple(collection.objects):
            if ob.get(POINT) == entry.uid and len(ob.users_collection) == 1 and not ob.library:
                bpy.data.objects.remove(ob, do_unlink=True)
    if owned and not collection.objects and not collection.children and collection.users == 1:
        bpy.data.collections.remove(collection)
    elif draft.collection.children.get(collection.name) is collection:
        draft.collection.children.unlink(collection)


def reset(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (not reload and (draft.source, draft.tags_root) == (str(path), str(root))):
        return
    if draft.collection.users == 2 and not draft.collection.library:
        for entry in draft.rows:
            clear_flock(draft, entry)
    collection, draft.collection = draft.collection, None
    if not collection.objects and not collection.children and collection.users == 1:
        bpy.data.collections.remove(collection)
    elif context.scene.collection.children.get(collection.name) is collection:
        context.scene.collection.children.unlink(collection)
    draft.rows.clear()
    draft.palette.clear()
    draft.source = draft.tags_root = draft.baseline = ''


def load(context, path, root):
    draft = draft_for(context.scene)
    if draft.collection and (draft.source, draft.tags_root) == (str(path), str(root)):
        return draft
    model = tags.read(path, root)
    reset(context, path, root)
    draft.source, draft.tags_root, draft.baseline = str(path), str(root), tags.encode(model)
    _saved.pop(save_history.key(context.scene, draft.source), None)
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    draft.scale, draft.forward = cs.scale, cs.forward
    draft.collection = bpy.data.collections.new('Flocks')
    draft.collection[COLLECTION] = str(path)
    context.scene.collection.children.link(draft.collection)
    for flock in model.rows:
        make_flock(context, draft, flock)
    set_palettes(draft, model.palettes)
    draft.index = 0
    changed(scene=context.scene)
    return draft


def read_point(scene, ob, old):
    props = ob.nwo_flock_point
    prior = old or tags.Marker(props.uid, props.tag_name, (0., 0., 0.))
    pose = mission.sample(ob, marker_pose(prior), scene)
    if props.family == 'destinations' and any(abs(v) > 1e-5 for v in pose.rotation):
        raise ValueError(f'{ob.name}: destinations use position without rotation.')
    return replace(prior, name=props.tag_name, position=pose.position, facing=pose.rotation[:2], radius=props.radius,
                   weight=props.weight, ground=props.ground, kind=props.kind, penetration=props.penetration,
                   volume=props.volume, volume_key=props.volume_key)


def collect(context, draft):
    if context.scene.library or context.scene.override_library or draft.collection.users != 2:
        raise ValueError('Use a local scene with its own flock collection.')
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (draft.scale, draft.forward):
        raise ValueError('Restore the scene units and forward axis used to load this flock editor.')
    context.view_layer.update()
    before = baseline(context.scene, draft)
    original = {p.uid: p for flock in decode(draft.baseline).rows
                for p in (*flock.sources, *flock.destinations)}
    rows, points = [], set()
    for entry in draft.rows:
        if (entry.collection is None or entry.collection.users != 2 or entry.collection.library
                or draft.collection.children.get(entry.collection.name) is not entry.collection):
            raise ValueError('Restore the flock collection or use Delete Flock in the editor.')
        children = {family: [] for family in FAMILY_NAMES}
        for ob in entry.collection.objects:
            if not ob.get(POINT):
                continue
            p = ob.nwo_flock_point
            if p.uid in points or p.flock != entry.uid or p.family not in children:
                raise ValueError('Use the flock editor to duplicate or move a marker to a different flock.')
            points.add(p.uid)
            children[p.family].append((p.order, read_point(context.scene, ob, original.get(p.uid))))
        fields = {key: getattr(entry, key) for key in FIELDS}
        fields.update({key: tuple(fields[key]) for key in tags.RANGES})
        fields.update({key: tuple(point for _, point in sorted(items, key=lambda item: item[0])) for key, items in children.items()})
        rows.append(tags.Flock(entry.uid, entry.name, flags=tuple(flag for flag in tags.FLAGS if flag in entry.flags), **fields))
    return tags.Edit(before, replace(before, rows=tuple(rows), palettes=palettes(draft)))


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (draft.source, draft.tags_root) != (str(path), str(root)):
        return None
    edit = collect(context, draft)
    return edit if include_unchanged or edit.before != edit.after else None


def protects(context, path, root, reload=False):
    draft = draft_for(context.scene)
    if not draft or not draft.collection or (not reload and (draft.source, draft.tags_root) == (str(path), str(root))):
        return False
    try:
        return edit_for(context, draft.source, draft.tags_root) is not None
    except (ValueError, RuntimeError):
        return True


def accept_saved(scene, saved):
    if saved is None:
        return lambda: None
    draft = draft_for(scene)
    key = save_history.key(scene, draft.source)
    previous, cached = draft.baseline, _saved.get(key)
    previous_palettes = palettes(draft)
    rows = {row.uid: row for row in saved.catalog.rows}
    previous_links = []
    for entry in draft.rows:
        row = rows[entry.uid]
        previous_links.append((entry, 'volume', entry.volume))
        previous_links.append((entry, 'volume_key', entry.volume_key))
        entry.volume = row.volume
        entry.volume_key = ''
        destinations = {point.uid: point.volume for point in row.destinations}
        for ob in entry.collection.objects:
            marker = ob.nwo_flock_point
            if marker.uid in destinations:
                previous_links.append((marker, 'volume', marker.volume))
                previous_links.append((marker, 'volume_key', marker.volume_key))
                marker.volume = destinations[marker.uid]
                marker.volume_key = ''
    draft.baseline = tags.encode(saved.catalog)
    _saved[key] = saved.catalog
    if previous_palettes != saved.catalog.palettes:
        set_palettes(draft, saved.catalog.palettes)
    changed(scene=scene)

    def restore():
        draft.baseline = previous
        if cached is None:
            _saved.pop(key, None)
        else:
            _saved[key] = cached
        if palettes(draft) != previous_palettes:
            set_palettes(draft, previous_palettes)
        for row, key_name, value in previous_links:
            setattr(row, key_name, value)
        changed(scene=scene)
    return restore


def unique_name(prefix, names):
    names = {name.casefold() for name in names}
    for i in range(1, len(names)+2):
        candidate = f'{prefix}_{i:02}'
        if candidate.casefold() not in names:
            return candidate


def select_point(context, ob):
    context.view_layer.update()
    if context.view_layer.objects.get(ob.name) is None:
        return
    for previous in context.selected_objects:
        previous.select_set(False)
    ob.select_set(True)
    context.view_layer.objects.active = ob


class NWO_OT_EditFlock(bpy.types.Operator):
    bl_idname = 'nwo.scenario_flock_edit'
    bl_label = 'Edit Flock'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=tuple((a, a, '') for a in
        ('ADD', 'DUPLICATE', 'DELETE', 'SOURCE', 'DESTINATION', 'DUPLICATE_POINT', 'DELETE_POINT', 'SELECT_POINT',
         'MOVE_POINT_UP', 'MOVE_POINT_DOWN')))
    point: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        try:
            draft = draft_for(context.scene)
            if not draft or not draft.collection or context.mode != 'OBJECT':
                raise ValueError('Open Halo Set Dressing in Object Mode first.')
            action = self.action
            entry = selected(draft)
            if action in ('DUPLICATE_POINT', 'DELETE_POINT', 'MOVE_POINT_UP', 'MOVE_POINT_DOWN') and not self.point:
                owner = context.object.get(POINT) if context.object else None
                if owner is not None:
                    entry = next((row for row in draft.rows if row.uid == owner), None)
            if action in ('ADD', 'DUPLICATE'):
                if len(draft.rows) >= 50:
                    raise ValueError('Reach scenarios support at most 50 flocks.')
                name = unique_name('flock', (row.name for row in draft.rows))
                uid = uuid4().hex
                if action == 'DUPLICATE' and entry:
                    original = next(f for f in collect(context, draft).after.rows if f.uid == entry.uid)
                    children = {}
                    for family, label in FAMILY_NAMES.items():
                        points = getattr(original, family)
                        reserved = {point.name.casefold() for point in points if tags.NAME.fullmatch(point.name)}
                        used = set()
                        copies = []
                        for point in points:
                            candidate = point.name
                            if not tags.NAME.fullmatch(candidate) or candidate.casefold() in used:
                                candidate = unique_name(label.lower(), reserved | used)
                            copies.append(replace(point, uid=uuid4().hex, name=candidate, binding=(-1, -1)))
                            used.add(candidate.casefold())
                        children[family] = tuple(copies)
                    flock = replace(original, uid=uid, name=name, **children)
                else:
                    root = Path(draft.tags_root)
                    definition, creature, big_creature = (next((i for i, path in enumerate(group) if path and (root/path).is_file()), -1)
                                                          for group in palettes(draft))
                    big = creature < 0 <= big_creature
                    flags = ('not initially created', 'big battle squad') if big else ('not initially created',)
                    flock = tags.Flock(uid, name, definition=definition,
                                       bsp=0 if baseline(context.scene, draft).bsps else -1,
                                       creature=creature, big_creature=big_creature if big else -1, flags=flags)
                make_flock(context, draft, flock)
                draft.index = len(draft.rows)-1
                return {'FINISHED'}
            if not entry:
                raise ValueError('Select a flock first.')
            if entry.collection is None or draft.collection.users != 2:
                raise ValueError('Use a local flock collection in this scene.')
            if action == 'DELETE':
                uid = entry.uid
                clear_flock(draft, entry)
                draft.rows.remove(draft.index)
                draft.index = max(0, min(draft.index, len(draft.rows)-1))
                for item in draft.rows:
                    if item.enemy == uid:
                        item.enemy = ''
                changed(scene=context.scene)
                return {'FINISHED'}
            original = next((ob for ob in entry.collection.objects if ob.nwo_flock_point.uid == self.point), None) if self.point else context.object
            valid = original and original.get(POINT) == entry.uid and entry.collection.objects.get(original.name) is original
            if action in ('DELETE_POINT', 'DUPLICATE_POINT', 'SELECT_POINT', 'MOVE_POINT_UP', 'MOVE_POINT_DOWN') and not valid:
                raise ValueError('Select a marker in this flock.')
            if action == 'SELECT_POINT':
                select_point(context, original)
                return {'FINISHED'}
            if action == 'DELETE_POINT':
                if len(original.users_collection) != 1 or original.library or original.override_library:
                    raise ValueError('Use a local marker linked only to its flock.')
                bpy.data.objects.remove(original, do_unlink=True)
                changed(scene=context.scene)
                return {'FINISHED'}
            if action in ('MOVE_POINT_UP', 'MOVE_POINT_DOWN'):
                points = ordered_points(entry, original.nwo_flock_point.family)
                index = points.index(original)
                other = index-1 if action == 'MOVE_POINT_UP' else index+1
                if not 0 <= other < len(points):
                    return {'CANCELLED'}
                points[index], points[other] = points[other], points[index]
                for order, ob in enumerate(points):
                    ob.nwo_flock_point.order = order
                changed(scene=context.scene)
                return {'FINISHED'}
            family = original.nwo_flock_point.family if action == 'DUPLICATE_POINT' else ('sources' if action == 'SOURCE' else 'destinations')
            siblings = [ob.nwo_flock_point for ob in entry.collection.objects if ob.get(POINT) == entry.uid and ob.nwo_flock_point.family == family]
            if len(siblings) >= 10:
                raise ValueError(f'Reach supports up to ten {family} per flock.')
            name = unique_name(FAMILY_NAMES[family].lower(), (p.tag_name for p in siblings))
            index = max((p.order for p in siblings), default=-1)+1
            uid = uuid4().hex
            if action == 'DUPLICATE_POINT':
                marker = replace(read_point(context.scene, original, None), uid=uid, name=name)
            else:
                cs = CoordinateSystem.from_scene(context.scene.nwo)
                from ... import import_transform
                axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
                position = tuple((axes.transposed() @ context.scene.cursor.location)*cs.to_world_scale)
                marker = tags.Marker(uid, name, position)
            select_point(context, make_point(context, entry, family, marker, index))
            return {'FINISHED'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


@lru_cache(maxsize=64)
def reference_items(pairs):
    return tuple((key, label, '', index) for index, (key, label) in enumerate(pairs))


def choices(context, target):
    draft = draft_for(context.scene) if context and context.scene else None
    if not draft or not draft.baseline:
        return (('-1', 'None'),)
    model = baseline(context.scene, draft)
    if target == 'enemy':
        entry = selected(draft)
        return (('none', 'None'), *((row.uid, row.name or 'Unnamed Flock') for row in draft.rows if row != entry))
    paths = dict(zip(REFERENCE_FIELDS[:3], palettes(draft)))
    refs = paths.get(target, model.bsps if target == 'bsp' else model.volumes)
    results = (('-1', 'None'), *((str(i), PureWindowsPath(value).stem if value else f'Unnamed {i+1}') for i, value in enumerate(refs)))
    if target in {'volume', 'destination_volume'}:
        from . import trigger_volumes
        collection, _ = trigger_volumes.ledger(context.scene, Path(draft.source))
        if collection is not None:
            results += tuple((f'trigger:{props.identity}', props.tag_name or ob.name)
                             for ob in collection.objects if (props := ob.nwo_trigger_box).identity
                             and props.index < 0 and not props.restriction)
    return results


class NWO_OT_FlockReference(bpy.types.Operator):
    bl_idname = 'nwo.scenario_flock_reference'
    bl_label = 'Choose Flock Reference'
    bl_options = {'UNDO'}
    bl_property = 'choice'
    target: bpy.props.StringProperty(options={'HIDDEN'})
    choice: bpy.props.EnumProperty(items=lambda self, context: reference_items(choices(context, self.target)))

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        entry = selected(draft)
        if not entry or self.choice not in dict(choices(context, self.target)):
            return {'CANCELLED'}
        if self.target == 'destination_volume':
            ob = context.object
            if not ob or ob.get(POINT) != entry.uid or ob.nwo_flock_point.family != 'destinations':
                return {'CANCELLED'}
            target = ob.nwo_flock_point
        elif self.target == 'volume':
            target = entry
        elif self.target in REFERENCE_FIELDS:
            setattr(entry, self.target, ('' if self.choice == 'none' else self.choice) if self.target == 'enemy' else int(self.choice))
            return {'FINISHED'}
        else:
            return {'CANCELLED'}
        target.volume_key = self.choice.removeprefix('trigger:') if self.choice.startswith('trigger:') else ''
        target.volume = -1 if target.volume_key else int(self.choice)
        return {'FINISHED'}


class NWO_OT_FlockPaletteAdd(bpy.types.Operator):
    bl_idname = 'nwo.scenario_flock_palette_add'
    bl_label = 'Choose Flock Palette Tag'
    bl_options = {'UNDO'}
    family: bpy.props.IntProperty(min=0, max=2)
    slot: bpy.props.IntProperty(default=-1, min=-1, options={'HIDDEN'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def description(cls, context, properties):
        if properties.slot >= 0:
            return 'Replace the palette tag for all flocks that use this entry'
        return 'Add a tag to the flock palette'

    def invoke(self, context, event):
        draft = draft_for(context.scene)
        if not draft or not draft.collection:
            return {'CANCELLED'}
        paths = palettes(draft)[self.family]
        self.filepath = (str(Path(draft.tags_root)/paths[self.slot]) if 0 <= self.slot < len(paths)
                         else str(Path(draft.tags_root))+'\\')
        self.filter_glob = tag_file_filter(tags.PALETTES[self.family][3])
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        try:
            draft = draft_for(context.scene)
            if not draft or not draft.collection:
                raise ValueError('Open Halo Set Dressing first.')
            root = Path(draft.tags_root)
            path = tags.tag_path(Path(self.filepath).absolute().relative_to(root).as_posix(), tags.PALETTES[self.family][3])
            paths = palettes(draft)[self.family]
            if not (root/path).is_file() or any(name.casefold() == path.casefold() and i != self.slot
                                               for i, name in enumerate(paths)):
                raise ValueError('Choose an existing project tag that is outside this palette.')
            if self.slot >= 0:
                rows = [item for item in draft.palette if item.family == self.family]
                if self.slot >= len(rows):
                    raise ValueError('The selected palette entry changed. Choose it again.')
                rows[self.slot].path = path
            else:
                if len(paths) >= tags.PALETTES[self.family][4]:
                    raise ValueError('The flock palette is full.')
                record = draft.palette.add()
                record.path, record.family = path, self.family
            changed(scene=context.scene)
            return {'FINISHED'}
        except (OSError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


def reference(layout, context, key, index, label, *, volume_key=''):
    row = layout.row(align=True)
    row.label(text=label)
    pairs = dict(choices(context, key))
    value = f'trigger:{volume_key}' if volume_key else str(index) if index != '' else 'none'
    missing = 'Missing Trigger' if volume_key else 'Invalid Reference'
    row.operator('nwo.scenario_flock_reference', text=pairs.get(value, missing), icon='DOWNARROW_HLT').target = key
    if key in REFERENCE_FIELDS[:3] and index >= 0 and value in pairs:
        replace_tag = row.operator('nwo.scenario_flock_palette_add', text='', icon='FILE_REFRESH')
        replace_tag.family, replace_tag.slot = REFERENCE_FIELDS.index(key), index


def preview_view(context, draft):
    from .. import game_view
    view = game_view._live
    if not (view and view.sapien_sync and draft and draft.source and view.scene == context.scene and not view.suspended
            and game_view.sapien_session(view.session)):
        return None
    relative = view.map[0].replace('\\', '/').removesuffix('.scenario')+'.scenario'
    if (Path(view.session.project_path, 'tags', relative)).resolve() == Path(draft.source):
        return view
    return None


class NWO_OT_FlockPreview(bpy.types.Operator):
    bl_idname = 'nwo.scenario_flock_preview'
    bl_label = 'Preview Flock'
    bl_description = 'Control the selected flock in the loaded Sapien session'
    action: bpy.props.EnumProperty(items=(('CREATE','Create','Create the synced flock in Sapien'),
        ('START','Start','Start production'), ('STOP','Stop','Stop producing new boids'),
        ('DELETE','Remove','Remove this flock from the running session'),
        ('INSPECT','Inspect','Count the selected flock’s boids in the running session')))

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return selected(draft) is not None and preview_view(context, draft) is not None

    def execute(self, context):
        from ...game import sapien_flocks
        from .. import haloscript
        draft = draft_for(context.scene)
        entry = selected(draft)
        view = preview_view(context, draft)
        try:
            if not view or not entry:
                raise ValueError('Open the flock’s scenario in Sapien Live View first.')
            if haloscript._busy(view.session.pid):
                raise ValueError('Wait for the current Halo Bridge command.')
            sampler = view.sapien_sync.flocks
            writer = view.sapien_sync.state.get('flocks')
            if (writer and self.action in {'DELETE', 'STOP', 'INSPECT'}
                    and any(row.uid == entry.uid for row in writer.current.rows)):
                # A pending layout edit may require stopping its current
                # preview before the requested definition can be applied.
                model = writer.current
            else:
                edit = collect(context, draft)
                before = next((row for row in edit.before.rows if row.uid == entry.uid), None)
                after = next(row for row in edit.after.rows if row.uid == entry.uid)
                if writer and sapien_flocks.authored(writer.current) == sapien_flocks.authored(edit.after):
                    model = writer.current
                elif before == after and edit.before.palettes == edit.after.palettes:
                    model = edit.before
                else:
                    raise ValueError(sampler.error or 'Wait for the flock edits to sync before previewing.')
            self.sampler, self.uid = sampler, entry.uid
            self.future = sapien_flocks.submit(view.session, (view.connections, view.map), model, entry.uid, self.action)
            self.timer = context.window_manager.event_timer_add(.1, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def modal(self, context, event):
        if event.type != 'TIMER' or getattr(event, 'timer', self.timer) != self.timer:
            return {'PASS_THROUGH'}
        if not self.future.done():
            return {'RUNNING_MODAL'}
        self.remove_timer(context)
        try:
            result = self.future.result()
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if self.action == 'INSPECT':
            self.sampler.runtime = self.uid, result
        else:
            self.sampler.runtime = None
            if self.action == 'DELETE':
                self.sampler.retry()
            message = {'CREATE': 'Created', 'START': 'Started', 'STOP': 'Stopped', 'DELETE': 'Removed'}[self.action]
            self.report({'INFO'}, f'{message} {result} in Sapien.')
        if context.area:
            context.area.tag_redraw()
        return {'FINISHED'}

    def cancel(self, context):
        self.remove_timer(context)
        self.future.cancel()

    def remove_timer(self, context):
        if getattr(self, 'timer', None) is not None:
            context.window_manager.event_timer_remove(self.timer)
            self.timer = None


class NWO_OT_RetryFlockChanges(bpy.types.Operator):
    bl_idname = 'nwo.retry_flock_changes'
    bl_label = 'Retry Flock Changes'

    def execute(self, context):
        view = preview_view(context, draft_for(context.scene))
        if view is None:
            return {'CANCELLED'}
        view.sapien_sync.flocks.retry()
        return {'FINISHED'}


def ordered_points(entry, family):
    return sorted((ob for ob in entry.collection.objects if ob.nwo_flock_point.flock == entry.uid
                   and ob.nwo_flock_point.family == family), key=lambda ob: ob.nwo_flock_point.order)


def draw(layout, context):
    draft = draft_for(context.scene)
    if not draft or not draft.collection:
        layout.label(text='Load this scenario to edit its flocks.')
        return
    layout.template_list('UI_UL_list', 'scenario_flocks', draft, 'rows', draft, 'index', rows=3)
    row = layout.row(align=True)
    for action, label, icon in (('ADD', 'Add', 'ADD'), ('DUPLICATE', 'Duplicate', 'DUPLICATE'), ('DELETE', 'Delete', 'TRASH')):
        row.operator('nwo.scenario_flock_edit', text=label, icon=icon).action = action
    entry = selected(draft)
    view = preview_view(context, draft)
    if entry and entry.collection:
        box = layout.box();box.prop(entry, 'name')
        reference(box, context, 'definition', entry.definition, 'Definition')
        creature = 'big_creature' if 'big battle squad' in entry.flags else 'creature'
        reference(box, context, creature, getattr(entry, creature), 'Creature')
        reference(box, context, 'bsp', entry.bsp, 'BSP')
        reference(box, context, 'volume', entry.volume, 'Boundary', volume_key=entry.volume_key)
        box.prop(entry, 'production');box.prop(entry, 'count');box.prop(entry, 'scale')
        box.prop(draft, 'details')
        if draft.details:
            box.prop(entry, 'flags')
            reference(box, context, 'enemy', entry.enemy, 'Enemy Flock')
            for key in ('margin', 'source_fade', 'destination_fade', 'destroy_duration', 'enemy_distance'):
                box.prop(entry, key)
        for family, title in FAMILY_NAMES.items():
            box = layout.box()
            row = box.row();row.label(text=title+'s')
            row.operator('nwo.scenario_flock_edit', text='', icon='ADD').action = title.upper()
            for ob in ordered_points(entry, family):
                props = ob.nwo_flock_point
                op = box.operator('nwo.scenario_flock_edit', text=props.tag_name or ob.name,
                                  icon='EMPTY_AXIS' if family == 'sources' else 'EMPTY_DATA', depress=ob==context.object)
                op.action, op.point = 'SELECT_POINT', props.uid
        if context.object and context.object.get(POINT) == entry.uid:
            draw_point(layout.box(), context)
        if view:
            box = layout.box()
            box.label(text='Live Preview', icon='PLAY')
            row = box.row(align=True)
            for action, label in (('CREATE','Create'), ('START','Start'), ('STOP','Stop'), ('DELETE','Remove')):
                row.operator('nwo.scenario_flock_preview', text=label).action = action
            sampler = view.sapien_sync.flocks
            box.operator('nwo.scenario_flock_preview', text='Inspect Live', icon='VIEWZOOM').action = 'INSPECT'
            if not sampler.error and sampler.runtime and sampler.runtime[0] == entry.uid:
                snapshot = sampler.runtime[1]
                if snapshot.handle == 0xffffffff:
                    box.label(text='Inactive')
                else:
                    state = 'Producing' if snapshot.producing else 'Production stopped'
                    count = f'{len(snapshot.positions)}+' if snapshot.truncated else str(len(snapshot.positions))
                    box.label(text=f'{state} · {count} boids')
    if view and view.sapien_sync.flocks.error:
        from textwrap import wrap
        box = layout.box()
        for line in wrap(view.sapien_sync.flocks.error, max(25, int(context.region.width/7))):
            box.label(text=line)
        box.operator('nwo.retry_flock_changes', icon='FILE_REFRESH')
    elif view and (writer := view.sapien_sync.state.get('flocks')) and writer.preview_restarts:
        from textwrap import wrap
        box = layout.box()
        for line in wrap(writer.preview_issue, max(25, int(context.region.width/7))):
            box.label(text=line)
        box.operator('nwo.retry_flock_changes', text='Retry Flock Previews', icon='FILE_REFRESH')
    if draft.details or not entry:
        row = layout.column(align=True)
        for i, label in enumerate(PALETTE_LABELS):
            row.operator('nwo.scenario_flock_palette_add', text='Add '+label, icon='ADD').family=i


def draw_point(layout, context):
    point = context.object.nwo_flock_point
    layout.prop(point, 'tag_name')
    layout.prop(point, 'radius')
    if point.family == 'sources':
        layout.prop(point, 'ground');layout.prop(point, 'weight')
    else:
        layout.prop(point, 'kind');layout.prop(point, 'penetration')
        reference(layout, context, 'destination_volume', point.volume, 'Destination Volume', volume_key=point.volume_key)
    row = layout.row(align=True)
    row.operator('nwo.scenario_flock_edit', text='Duplicate', icon='DUPLICATE').action = 'DUPLICATE_POINT'
    row.operator('nwo.scenario_flock_edit', text='Delete', icon='TRASH').action = 'DELETE_POINT'
    row.operator('nwo.scenario_flock_edit', text='', icon='TRIA_UP').action = 'MOVE_POINT_UP'
    row.operator('nwo.scenario_flock_edit', text='', icon='TRIA_DOWN').action = 'MOVE_POINT_DOWN'


class NWO_PT_FlockPoint(bpy.types.Panel):
    bl_label = 'Flock Marker'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        return context.object and bool(context.object.get(POINT)) and workspaces.mode(context.workspace)=='DRESSING'

    def draw(self, context):
        draw_point(self.layout, context)


CLASSES = (NWO_FlockEntry, NWO_FlockPoint, NWO_FlockPalette, NWO_FlockDraft,
           NWO_OT_EditFlock, NWO_OT_FlockReference, NWO_OT_FlockPaletteAdd, NWO_OT_FlockPreview,
           NWO_OT_RetryFlockChanges, NWO_PT_FlockPoint)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_flock_draft = bpy.props.PointerProperty(type=NWO_FlockDraft)
    bpy.types.Object.nwo_flock_point = bpy.props.PointerProperty(type=NWO_FlockPoint)


def unregister():
    _saved.clear()
    decode.cache_clear()
    del bpy.types.Object.nwo_flock_point
    del bpy.types.Scene.nwo_flock_draft
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
