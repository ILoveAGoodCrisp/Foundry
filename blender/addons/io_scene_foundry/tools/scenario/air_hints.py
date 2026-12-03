"""Curve and volume authoring in Halo AI Navigation."""
from collections import Counter
from dataclasses import replace
from functools import lru_cache
from math import cos, sin, pi
from pathlib import Path
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from ...coordinate_system import CoordinateSystem, axis_rotation
from ...tags import scenario_air_hints as tags
from . import workspaces

ROW = 'foundry_air_hint'
COLLECTION = 'foundry_ai_air_hints'
_saved = {}
_loading = False
_draw = None
_volume_cache = (None, None, None)


def draft_for(scene): return getattr(scene, 'nwo_air_hint_draft', None)
@lru_cache(maxsize=8)
def decode(text): return tags.decode(text)
def key(scene, d): return scene.session_uid, d.source


def changed(self=None, context=None):
    if _loading: return
    from ..game_view_sapien_air_hints import changed as notify
    notify(self, context)
    if context and context.screen:
        for a in context.screen.areas: a.tag_redraw()


def selected(context, d):
    ob = context.active_object
    return ob if ob and d.collection and ob.name in d.collection.objects and ROW in ob else None


def world(cs, p): return tuple((axis_rotation(cs.to_halo_rotation).to_3x3() @ Vector(p))*cs.to_world_scale)


def snapshot(context, d, slots=None):
    cs = CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale, cs.forward) != (d.scale, d.forward): raise ValueError('Restore the units and forward axis used to load hints.')
    base = decode(d.baseline); rows = []
    if slots is None:
        slots = tags.area_slots(base.layout, flight_navigation(context.scene, d))
    routes = dict(zip((h.uid for h in base.rows if h.kind == 'FLIGHT'), base.flight_slots))
    if context.scene.library or context.scene.override_library: raise ValueError('Use a local scene for navigation editing.')
    for ob in d.collection.objects if d.collection else ():
        if ROW not in ob: continue
        if ob.library or ob.override_library or ob.parent or ob.constraints or ob.animation_data or ob.modifiers:
            raise ValueError('Use local hints without parents, modifiers, constraints or animation.')
        h = ob.nwo_air_hint; uid = ob[ROW]
        old = next((r for r in base.rows if r.uid == uid), None)
        if h.kind == 'AVOIDANCE':
            if ob.type != 'EMPTY' or min(ob.scale) <= 0 or max(ob.scale)-min(ob.scale) > 1e-5: raise ValueError('Avoidance volumes support positive uniform scale only.')
            direction = axis_rotation(cs.to_halo_rotation).to_3x3() @ (ob.matrix_world.to_quaternion() @ Vector((0,0,1)))
            row = tags.Hint(uid, h.kind, (world(cs, ob.matrix_world.translation),), h.bsp,
                shape=h.shape, radius=h.radius*ob.scale.x, height=h.height*ob.scale.x, direction=tuple(direction))
            if old and h.shape == 'sphere': row = replace(row, height=old.height, direction=old.direction)
        else:
            if ob.type != 'CURVE' or ob.data.users != 1 or len(ob.data.splines) != 1 or ob.data.shape_keys: raise ValueError('Use one unshared curve per flight route.')
            if ob.mode == 'EDIT': ob.update_from_editmode()
            spline = ob.data.splines[0]
            if spline.use_cyclic_u: raise ValueError('Flying AI routes must have open ends.')
            if h.kind == 'FLIGHT':
                if spline.type != 'POLY': raise ValueError('Flight hints use a poly curve.')
                points = tuple(world(cs, ob.matrix_world @ Vector(p.co[:3])) for p in spline.points)
                targets = resolved_links(h.areas, slots, routes.get(uid, ()))
                row = tags.Hint(uid, h.kind, points, bsp=-1, areas=tuple(sorted({pair for _, pair in targets})))
            else:
                if spline.type != 'BEZIER': raise ValueError('Spline hints use a Bezier curve.')
                points = tuple(world(cs, ob.matrix_world @ p.co) for p in spline.bezier_points)
                tangents = []; flags = []
                for p in spline.bezier_points:
                    right, left = p.handle_right-p.co, p.co-p.handle_left
                    if (right-left).length*cs.to_world_scale > 2e-4: raise ValueError('Keep spline handles mirrored: Reach stores one tangent per control point.')
                    tangents.append(world(cs, ob.matrix_world.to_3x3() @ (right*.6))) # Hermite derivative = tangent * 5.
                    flags.append(p.radius < .5)
                row = tags.Hint(uid, h.kind, points, h.bsp, h.spline_name, radius=h.radius,
                               interval=h.interval, tangents=tuple(tangents), flags=tuple(flags))
        if old:
            # Avoid synthetic edits from matrix and float round trips.
            updates = {}
            for name in ('points', 'tangents'):
                a, b = getattr(row, name), getattr(old, name)
                if len(a)==len(b) and all(abs(x-y)<max(1e-4,abs(y)*2e-7) for p,q in zip(a,b) for x,y in zip(p,q)): updates[name]=b
            if all(abs(x-y)<1e-5 for x,y in zip(row.direction,old.direction)): updates['direction']=old.direction
            row = replace(row, **updates)
        rows.append(row)
    # Collection order is not an authored index. Retain baseline slots and
    # append new identities deterministically, including after native undo.
    order = {r.uid:i for i,r in enumerate(base.rows)}
    return replace(base, rows=tuple(sorted(rows, key=lambda r:(tuple(tags.BLOCKS).index(r.kind), order.get(r.uid,65536), r.uid))))


def live_edit(context, d):
    context.view_layer.update()
    upgrade_layout(context.scene, d)
    # Undo restores both the slot keys on the routes and the navigation edits
    # relative to this Blender checkpoint. The latest disk catalog may already
    # include those new areas, so its indices cannot interpret this draft.
    before = decode(d.baseline)
    navigation = flight_navigation(context.scene, d)
    slots = tags.area_slots(before.layout, navigation)
    after = replace(snapshot(context,d,slots), areas=tuple(after for _, after, _ in slots.values() if after is not None))
    edit = tags.Edit(before,after,navigation)
    projected = tags.inherited(edit)
    tags.validate(tags.Edit(projected, after), projected)
    return edit


def edit_for(context,path,root, *, include_unchanged=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (d.source,d.tags_root)!=(str(path),str(root)): return None
    edit=live_edit(context,d)
    return edit if include_unchanged or tags.values(tags.inherited(edit)) != tags.values(edit.after) else None


def accept_saved(scene,result):
    if result is None: return lambda:None
    d=draft_for(scene); old=d.baseline; cached=_saved.get(key(scene,d))
    before_links = []
    by_uid = dict(zip((h.uid for h in result.catalog.rows if h.kind == 'FLIGHT'), result.catalog.flight_slots))
    slots = tags.area_slots(result.catalog.layout, ())
    for ob in d.collection.objects if d.collection else ():
        uid = ob.get(ROW)
        if uid not in by_uid:
            continue
        rows = ob.nwo_air_hint.areas
        old_links = tuple((r.zone, r.area, r.area_key) for r in rows)
        new_links = tuple((*slots[k][1], k) for k in by_uid[uid])
        if old_links != new_links:
            before_links.append((ob, old_links))
            set_area_links(rows, new_links)
    d.baseline=tags.encode(result.catalog); _saved[key(scene,d)]=result.catalog
    def rollback():
        for ob, links in before_links:
            set_area_links(ob.nwo_air_hint.areas, links)
        d.baseline=old
        if cached is None: _saved.pop(key(scene,d),None)
        else: _saved[key(scene,d)]=cached
    return rollback


def set_area_links(rows, links):
    rows.clear()
    for zone, area, area_key in links:
        row = rows.add()
        row.zone, row.area, row.area_key = zone, area, area_key


def flight_navigation(scene, draft):
    from . import navigation_edit
    nav = navigation_edit.draft_for(scene)
    if not nav or (nav.source, nav.tags_root) != (draft.source, draft.tags_root):
        return ()
    return _flight_changes(nav.changes)


@lru_cache(maxsize=4)
def _flight_changes(changes):
    from . import navigation_edit
    return tags.navigation_changes(navigation_edit.display_data(changes))


def resolved_links(rows, slots, original_keys):
    result = []
    for row in rows:
        if row.area_key:
            keys = (row.area_key,)
        else:
            pair = row.zone, row.area
            keys = [key for key, (old, _, _) in slots.items() if old == pair]
            if len(keys) > 1:
                keys = [key for key in keys if key in original_keys]
            if not keys:
                raise ValueError(f'The saved flight assignment {pair[0]} / {pair[1]} has no matching area.')
        for key in keys:
            if key not in slots:
                raise ValueError('The flight assignment and navigation draft use different area slots.')
            current = slots[key][1]
            if current is not None:
                result.append((key, current))
    return result


def area_choices(context, draft):
    saved = decode(draft.baseline)
    if not saved.layout and saved.areas:
        counts = Counter(saved.areas)
        return [('', pair, pair, counts[pair] == 1) for pair in saved.areas]
    slots = tags.area_slots(saved.layout, flight_navigation(context.scene, draft))
    counts = Counter(current for _, current, _ in slots.values() if current is not None)
    return [(key, old, current, counts[current] == 1)
            for key, (old, current, _) in slots.items() if current is not None]


def area_label(key, pair):
    zone, name = pair
    if key:
        zi, ai = map(int, key.split(':'))
        zone = zone or f'Zone {zi + 1}'
        name = name or f'Area {ai + 1}'
    return f'{zone or "Unnamed zone"} / {name or "Unnamed area"}'


def menu_owner(context, draft, ob):
    from . import navigation_edit
    nav = navigation_edit.draft_for(context.scene)
    revision = nav.revision if nav and nav.source == draft.source else ''
    return f'{ob.session_uid}:{decode(draft.baseline).revision}:{revision}'


def make(context,d,h, area_links=None):
    if not d.collection:
        d.collection=bpy.data.collections.new('AI Flying Navigation')
        context.scene.collection.children.link(d.collection);d.collection[COLLECTION]=True
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    name=h.name or {'AVOIDANCE':'Avoidance Volume','FLIGHT':'Flight Route','SPLINE':'Spline Route'}[h.kind]
    if h.kind=='AVOIDANCE':
        ob=bpy.data.objects.new(name,None); ob.location=cs.position(h.points[0],world_units=True)
        direction=axis_rotation(cs.from_halo_rotation).to_3x3() @ Vector(h.direction)
        if direction.length>1e-5: ob.rotation_euler=Vector((0,0,1)).rotation_difference(direction).to_euler()
        ob.empty_display_type='SPHERE'; ob.empty_display_size=cs.distance(h.radius,world_units=True)
    else:
        curve=bpy.data.curves.new(name,'CURVE');curve.dimensions='3D';curve.resolution_u=24
        s=curve.splines.new('POLY' if h.kind=='FLIGHT' else 'BEZIER')
        points=s.points if h.kind=='FLIGHT' else s.bezier_points;points.add(len(h.points)-1)
        for i,(p,pos) in enumerate(zip(points,h.points)):
            co=cs.position(pos,world_units=True)
            if h.kind=='FLIGHT':p.co=(*co,1)
            else:
                p.co=co;p.handle_left_type=p.handle_right_type='FREE'
                tangent=cs.position(tuple(v*5/3 for v in h.tangents[i]),world_units=True)
                p.handle_left=co-tangent;p.handle_right=co+tangent;p.radius=0 if h.flags[i] else 1
        ob=bpy.data.objects.new(name,curve)
    d.collection.objects.link(ob);ob[ROW]=h.uid;ob.hide_render=True;ob.nwo.export_this=False
    props=ob.nwo_air_hint
    for k in ('kind','bsp','shape','radius','height','interval'):setattr(props,k,getattr(h,k))
    props.spline_name=h.name
    if area_links is not None:
        set_area_links(props.areas, area_links)
    else:
        for zone, area in h.areas:
            r = props.areas.add()
            r.zone, r.area = zone, area
    return ob


def upgrade_layout(scene, draft):
    if '"layout"' in draft.baseline:
        return
    previous = decode(draft.baseline)
    current = tags.read(Path(draft.source), Path(draft.tags_root))
    if (previous.revision, previous.areas) != (current.revision, current.areas):
        raise ValueError('The saved AI area layout changed. Reload the flying navigation draft.')
    updated = replace(previous, layout=current.layout, flight_slots=current.flight_slots)
    draft.baseline = tags.encode(updated)
    _saved[key(scene, draft)] = updated


def load(context,path,root,*,reload=False):
    global _loading
    d=draft_for(context.scene)
    if d.baseline and (d.source,d.tags_root)==(str(path),str(root)) and not reload:
        upgrade_layout(context.scene, d)
        return
    if d.baseline and edit_for(context,d.source,d.tags_root):raise ValueError('Save hint edits before loading another scenario.')
    cat=tags.read(path,root);_loading=True
    try:
        if not d.collection:
            d.collection=bpy.data.collections.new('AI Flying Navigation');context.scene.collection.children.link(d.collection);d.collection[COLLECTION]=True
        for ob in tuple(d.collection.objects):bpy.data.objects.remove(ob,do_unlink=True)
        d.source,d.tags_root,d.baseline=str(path),str(root),tags.encode(cat)
        cs=CoordinateSystem.from_scene(context.scene.nwo);d.scale,d.forward=cs.scale,cs.forward
        flight_keys = iter(cat.flight_slots)
        slots = tags.area_slots(cat.layout, ())
        for h in cat.rows:
            links = [(*slots[k][1], k) for k in next(flight_keys)] if h.kind == 'FLIGHT' else None
            make(context, d, h, links)
        _saved[key(context.scene,d)]=cat
    finally:_loading=False
    changed(context=context);workspaces._visibility.clear()


def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return False
    try:return bool(edit_for(context,d.source,d.tags_root))
    except (ValueError,RuntimeError):return True


def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.baseline or (not reload and (d.source,d.tags_root)==(str(path),str(root))):return
    _saved.pop(key(context.scene,d),None)
    if d.collection:
        for ob in tuple(d.collection.objects):bpy.data.objects.remove(ob,do_unlink=True)
    d.baseline=''


class NWO_AirHintArea(bpy.types.PropertyGroup):
    zone:bpy.props.StringProperty(update=changed)
    area:bpy.props.StringProperty(update=changed)
    area_key:bpy.props.StringProperty()


class NWO_AirHint(bpy.types.PropertyGroup):
    kind:bpy.props.StringProperty()
    bsp:bpy.props.IntProperty(name='BSP Index',default=0,min=-1,max=15,update=changed)
    shape:bpy.props.EnumProperty(name='Shape',items=(('sphere','Sphere',''),('pill','Capsule','')),update=changed)
    radius:bpy.props.FloatProperty(name='Radius (wu)',default=1,min=.001,update=changed)
    height:bpy.props.FloatProperty(name='Capsule Length (wu)',default=2,min=0,update=changed)
    interval:bpy.props.FloatProperty(name='Time Between Points',default=1,min=0,unit='TIME',update=changed)
    spline_name:bpy.props.StringProperty(name='Spline Name',update=changed)
    areas:bpy.props.CollectionProperty(type=NWO_AirHintArea)


class NWO_AirHintDraft(bpy.types.PropertyGroup):
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()


def edit_route_points(context, draft, ob, append):
    editing = ob.mode == 'EDIT'
    if editing and len(context.objects_in_mode) != 1:
        raise ValueError('Edit one flying AI route at a time.')
    current = snapshot(context, draft)
    hint = next(h for h in current.rows if h.uid == ob[ROW])
    spline = ob.data.splines[0]
    bezier = hint.kind == 'SPLINE'
    points = spline.bezier_points if bezier else spline.points
    selected = [not p.hide and (not editing or (p.select_control_point if bezier else p.select)) for p in points]
    splits = [not append and a and b for a, b in zip(selected, selected[1:])]
    if not append and not any(splits):
        raise ValueError('Select both ends of a route segment to subdivide it.')
    count = len(points) + (1 if append else sum(splits))
    limit = tags.ROUTE_POINT_LIMITS[hint.kind]
    if count > limit:
        raise ValueError(f'Reach supports at most {limit} points per {hint.kind.lower()} hint.')
    for area in hint.areas:
        others = sum(len(h.points) for h in current.rows if h.uid != hint.uid and area in h.areas)
        if count + others > tags.AREA_POINT_LIMIT:
            raise ValueError(f'{area[0]} / {area[1]} would exceed {tags.AREA_POINT_LIMIT} flight points.')
    if append:
        end = ob.matrix_world.inverted() @ context.scene.cursor.location
        previous = Vector(points[-1].co[:3])
        direction = (end - previous) / 3
        cs = CoordinateSystem.from_scene(context.scene.nwo)
        delta = Vector(world(cs, ob.matrix_world.to_3x3() @ (end - previous)))
        # A handle one third of the chord produces a Reach tangent one fifth
        # of its length. The tag requires a tangent of at least .01 world units.
        if delta.length < (.05 if bezier else .0001):
            raise ValueError('Move the 3D cursor farther from the last route point.')
    flags = []
    if bezier and not append:
        for i, p in enumerate(points):
            flags.append(p.radius)
            if i < len(splits) and splits[i]:
                flags.append(p.radius)

    if editing:
        bpy.ops.object.mode_set(mode='OBJECT')
    try:
        spline = ob.data.splines[0]
        points = spline.bezier_points if bezier else spline.points
        if append:
            points.add(1)
            point = points[-1]
            if bezier:
                point.co = end
                point.handle_left_type = point.handle_right_type = 'FREE'
                point.handle_left, point.handle_right = end - direction, end + direction
                point.radius = 1
            else:
                point.co = (*end, 1)
            selected = [False] * (len(points) - 1) + [True]
        for point, select in zip(points, selected):
            if bezier:
                point.select_control_point = point.select_left_handle = point.select_right_handle = select
            else:
                point.select = select
        if not append:
            # Entering curve Edit Mode includes every selected curve. Isolate the
            # authored route before running Blender's subdivision operator.
            for other in context.selected_objects:
                if other != ob:
                    other.select_set(False)
            bpy.ops.object.mode_set(mode='EDIT')
            try:
                bpy.ops.curve.subdivide(number_cuts=1)
            finally:
                bpy.ops.object.mode_set(mode='OBJECT')
            if bezier:
                for point, flag in zip(ob.data.splines[0].bezier_points, flags, strict=True):
                    point.handle_left_type = point.handle_right_type = 'FREE'
                    point.handle_left = 2 * point.co - point.handle_right
                    point.radius = flag
    finally:
        if editing:
            bpy.ops.object.mode_set(mode='EDIT')


class NWO_OT_AirHintEdit(bpy.types.Operator):
    bl_idname='nwo.air_hint_edit';bl_label='Edit Flying AI Hint';bl_options={'REGISTER','UNDO'}
    action:bpy.props.StringProperty(default='ADD')
    kind:bpy.props.StringProperty(default='AVOIDANCE')
    area_index:bpy.props.IntProperty(default=-1)
    area_zone:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    area_name:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    area_key:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    route_key:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    menu_owner:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    source:bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})

    def execute(self,context):
        d=draft_for(context.scene);ob=selected(context,d)
        try:
            if not d.baseline:raise ValueError('Load Halo AI Navigation first.')
            upgrade_layout(context.scene, d)
            if self.action in {'MIRROR','ATTACH','SUBDIVIDE','APPEND'} and (not ob or ob.type!='CURVE'):
                raise ValueError('Select a route curve.')
            if self.action in {'MIRROR','ATTACH'} and ob.nwo_air_hint.kind!='SPLINE':
                raise ValueError('Select a spline hint.')
            if self.action=='AREA' and (not ob or ob.nwo_air_hint.kind!='FLIGHT'):
                raise ValueError('Select a flight hint.')
            if self.action in {'ADD','DUPLICATE','DELETE'} and context.object and context.object.mode!='OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')
            if self.action=='ADD':
                cs=CoordinateSystem.from_scene(context.scene.nwo);p=world(cs,context.scene.cursor.location)
                points=(p,) if self.kind=='AVOIDANCE' else (p,(p[0]+5,p[1],p[2]))
                h=tags.Hint(uuid4().hex,self.kind,points,bsp=-1 if self.kind=='FLIGHT' else 0,
                    tangents=((1.,0.,0.),)*len(points) if self.kind=='SPLINE' else (),flags=(False,)*len(points) if self.kind=='SPLINE' else ())
                ob=make(context,d,h)
            elif not ob:raise ValueError('Select a flying AI hint.')
            elif self.action=='DELETE':bpy.data.objects.remove(ob,do_unlink=True);ob=None
            elif self.action=='DUPLICATE':
                h=next(h for h in snapshot(context,d).rows if h.uid==ob[ROW])
                links = [(r.zone, r.area, r.area_key) for r in ob.nwo_air_hint.areas]
                ob=make(context,d,replace(h,uid=uuid4().hex,name=h.name+'_copy' if h.name else ''), links)
            elif self.action=='AREA':
                choices = area_choices(context, d)
                if self.route_key:
                    if self.route_key != ob[ROW] or self.source != d.source or self.menu_owner != menu_owner(context, d, ob):
                        raise ValueError('The active flight route changed. Open its area menu again.')
                    pair = self.area_zone, self.area_name
                    matches = [(key, current) for key, _, current, enabled in choices
                               if (key == self.area_key or not self.area_key) and current == pair and enabled]
                else:
                    # Existing callers may supply a saved catalog index.
                    saved = decode(d.baseline)
                    if not 0 <= self.area_index < len(saved.areas):
                        raise ValueError('Choose a saved AI area for this flight route.')
                    pair = saved.areas[self.area_index]
                    matches = [(key, current) for key, before, current, enabled in choices if before == pair and enabled]
                if len(matches) != 1:
                    raise ValueError('That AI area changed or is ambiguous. Choose its current entry.')
                slot, (zone, area) = matches[0]
                rows=ob.nwo_air_hint.areas
                prior = next(before for key, before, _, _ in choices if key == slot)
                existing=next((i for i,r in enumerate(rows) if r.area_key == slot or not r.area_key and (r.zone,r.area) == prior),None)
                if existing is not None:rows.remove(existing)
                else:r=rows.add();r.zone,r.area,r.area_key=zone,area,slot
            elif self.action=='MIRROR':
                mode=ob.mode
                if mode=='EDIT':bpy.ops.object.mode_set(mode='OBJECT')
                for p in ob.data.splines[0].bezier_points:
                    p.handle_left_type=p.handle_right_type='FREE';p.handle_left=2*p.co-p.handle_right
                if mode=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
            elif self.action=='ATTACH':
                mode=ob.mode
                if mode=='EDIT':bpy.ops.object.mode_set(mode='OBJECT')
                for p in ob.data.splines[0].bezier_points:
                    if p.select_control_point:p.radius=1 if p.radius<.5 else 0
                if mode=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
            elif self.action in {'APPEND', 'SUBDIVIDE'}:
                edit_route_points(context, d, ob, self.action == 'APPEND')
            if ob and ob.mode == 'OBJECT':
                for o in context.selected_objects:o.select_set(False)
                ob.select_set(True);context.view_layer.objects.active=ob
            changed(context=context);return {'FINISHED'}
        except (ValueError,IndexError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


class NWO_PT_AirHints(bpy.types.Panel):
    bl_label='Flying AI Navigation';bl_idname='NWO_PT_air_hints';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='Navigation'
    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='AI'
    def draw(self,context):
        layout=self.layout;d=draft_for(context.scene)
        if not d or not d.baseline:layout.label(text='Load an AI Navigation scenario.');return
        layout.label(text='Live View is required to save route changes.',icon='INFO')
        row=layout.row(align=True)
        for kind,label in (('AVOIDANCE','Volume'),('FLIGHT','Flight'),('SPLINE','Spline')):
            op=row.operator('nwo.air_hint_edit',text=label,icon='ADD');op.kind=kind
        from .jump_hints import retryable
        if retryable(context,'air_hints'):
            layout.operator('nwo.retry_hint_sync', icon='FILE_REFRESH').feature = 'air_hints'
        ob=selected(context,d)
        if not ob:layout.label(text='Select a volume or route to edit.');return
        h=ob.nwo_air_hint;layout.prop(ob,'name')
        if h.kind!='FLIGHT':
            layout.prop(h,'bsp')
            bsps=decode(d.baseline).bsps
            if 0<=h.bsp<len(bsps):layout.label(text=bsps[h.bsp],icon='OUTLINER_COLLECTION')
            layout.prop(h,'radius')
        if h.kind in {'FLIGHT', 'SPLINE'}:
            row = layout.row(align=True)
            row.operator('nwo.air_hint_edit',text='Append at Cursor',icon='ADD').action='APPEND'
            row.operator('nwo.air_hint_edit',text='Subdivide').action='SUBDIVIDE'
        if h.kind=='AVOIDANCE':
            layout.prop(h,'shape')
            if h.shape=='pill':layout.prop(h,'height')
        elif h.kind=='SPLINE':
            layout.prop(h,'spline_name');layout.prop(h,'interval')
            layout.operator('nwo.air_hint_edit',text='Mirror Tangent Handles').action='MIRROR'
            layout.operator('nwo.air_hint_edit',text='Toggle Segment Attach / Detach').action='ATTACH'
            layout.label(text='Edit Mode: move or subdivide curve points.')
        else:
            layout.label(text='Assigned AI Areas')
            # Keep large area lists out of the main inspector.
            layout.menu('NWO_MT_air_hint_areas',text='Choose AI Areas')
            if h.areas:
                choices = area_choices(context, d)
                for area in h.areas:
                    previous = area.zone, area.area
                    targets = [(key, current) for key, before, current, _ in choices
                               if (key == area.area_key if area.area_key else before == previous)]
                    if len(targets) == 1:
                        layout.label(text=area_label(*targets[0]))
                    else:
                        layout.label(text=area_label('', previous) + (' (pending removal)' if not targets else ''))
        row=layout.row(align=True)
        for action in ('DUPLICATE','DELETE'):row.operator('nwo.air_hint_edit',text=action.title()).action=action


class NWO_MT_AirHintAreas(bpy.types.Menu):
    bl_label='Assign Flight Areas';bl_idname='NWO_MT_air_hint_areas'
    def draw(self,context):
        d=draft_for(context.scene);ob=selected(context,d)
        if not ob or ob.nwo_air_hint.kind != 'FLIGHT':
            return
        assigned = {a.area_key for a in ob.nwo_air_hint.areas if a.area_key}
        legacy = {(a.zone, a.area) for a in ob.nwo_air_hint.areas if not a.area_key}
        choices = area_choices(context, d)
        owner = menu_owner(context, d, ob)
        for key, old, current, enabled in choices:
            line = self.layout.row()
            line.enabled = enabled
            zone, area = current
            label = area_label(key, current)
            if not enabled and old == current:
                label += ' (unavailable)'
            op=line.operator('nwo.air_hint_edit',text=label,icon='CHECKBOX_HLT' if key in assigned or old in legacy else 'CHECKBOX_DEHLT')
            op.action, op.area_zone, op.area_name, op.area_key = 'AREA', zone, area, key
            op.route_key, op.source = ob[ROW], d.source
            op.menu_owner = owner


def draw_volumes():
    global _volume_cache
    context=bpy.context;d=draft_for(context.scene)
    if (not d or not d.collection or workspaces.mode(context.workspace) != 'AI'
            or not context.space_data.overlay.show_overlays or not workspaces.editing_source(context.workspace, d.source)):
        return
    import gpu
    from gpu_extras.batch import batch_for_shader
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    objects=[ob for ob in d.collection.objects if ROW in ob and ob.nwo_air_hint.kind=='AVOIDANCE'
             and ob.visible_get(view_layer=context.view_layer, viewport=context.space_data)]
    signature=(cs,tuple((ob.session_uid,tuple(v for row in ob.matrix_world for v in row),ob.nwo_air_hint.shape,ob.nwo_air_hint.radius,ob.nwo_air_hint.height) for ob in objects))
    if signature==_volume_cache[0]:
        shader,batch=_volume_cache[1:]
        if batch:
            depth=gpu.state.depth_test_get()
            try:
                gpu.state.depth_test_set('LESS_EQUAL');shader.bind();shader.uniform_float('color',(.9,.35,.08,1));batch.draw(shader)
            finally:gpu.state.depth_test_set(depth)
        return
    points=[]
    for ob in objects:
        p=ob.nwo_air_hint;r=cs.distance(p.radius,world_units=True);length=cs.distance(p.height,world_units=True) if p.shape=='pill' else 0
        for axis in range(3):
            for end in ((0,length) if length else (0,)):
                ring=[]
                for i in range(49):
                    a=i*pi/24;v=[0.,0.,end];v[(axis+1)%3]+=r*cos(a);v[(axis+2)%3]+=r*sin(a);ring.append(ob.matrix_world@Vector(v))
                points.extend(p for pair in zip(ring,ring[1:]) for p in pair)
        if length:
            for x,y in ((r,0),(-r,0),(0,r),(0,-r)):points.extend((ob.matrix_world@Vector((x,y,0)),ob.matrix_world@Vector((x,y,length))))
    if not points:_volume_cache=(signature,None,None);return
    shader=gpu.shader.from_builtin('UNIFORM_COLOR');batch=batch_for_shader(shader,'LINES',{'pos':points})
    _volume_cache=(signature,shader,batch)
    depth=gpu.state.depth_test_get()
    try:
        gpu.state.depth_test_set('LESS_EQUAL');shader.bind();shader.uniform_float('color',(.9,.35,.08,1));batch.draw(shader)
    finally:gpu.state.depth_test_set(depth)


@persistent
def after_load(_):
    global _volume_cache
    _saved.clear();decode.cache_clear();_volume_cache=(None,None,None)


classes=(NWO_AirHintArea,NWO_AirHint,NWO_AirHintDraft,NWO_OT_AirHintEdit,NWO_MT_AirHintAreas,NWO_PT_AirHints)
def register():
    global _draw
    for c in classes:bpy.utils.register_class(c)
    bpy.types.Scene.nwo_air_hint_draft=bpy.props.PointerProperty(type=NWO_AirHintDraft)
    bpy.types.Object.nwo_air_hint=bpy.props.PointerProperty(type=NWO_AirHint)
    bpy.app.handlers.load_post.append(after_load)
    if not bpy.app.background:_draw=bpy.types.SpaceView3D.draw_handler_add(draw_volumes,(),'WINDOW','POST_VIEW')
def unregister():
    global _draw
    if _draw:bpy.types.SpaceView3D.draw_handler_remove(_draw,'WINDOW');_draw=None
    bpy.app.handlers.load_post.remove(after_load);after_load(None)
    del bpy.types.Scene.nwo_air_hint_draft;del bpy.types.Object.nwo_air_hint
    for c in reversed(classes):bpy.utils.unregister_class(c)
