"""Packed, editable decorator point clouds in Halo Set Dressing.

One cloud represents a source set. Unchanged clouds are reused by the live
sampler; there are no placement objects or idle per-point Python scans.
"""
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from textwrap import wrap
from uuid import uuid4
from weakref import WeakKeyDictionary
import struct

import bpy
import numpy as np
from mathutils import Quaternion,Vector

from ... import import_transform
from ...coordinate_system import CoordinateSystem
from ...game.sapien_edit_status import Phase
from ...tags import scenario_decorator_edits as tags,scenario_decorator_points as points
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import mission,workspaces

COLLECTION='foundry_scenario_decorators'
ROW='foundry_scenario_decorator_set'
ID='foundry_decorator_id'
CONTACT_OFFSET='foundry_decorator_contact_offset'
CONTACT_NORMAL='foundry_decorator_contact_normal'
ATTRS=(('rotation','FLOAT_COLOR','color',4),('scale','FLOAT','value',1),
       ('tint','FLOAT_COLOR','color',4),('type','INT','value',1),
       ('motion','INT','value',1),('ground','INT','value',1),('flags','INT','value',1))
_saved={}
_ids={}
_loading=False
_keymaps=[]
_type_files={}
_reference_clouds=WeakKeyDictionary()


def draft_for(scene):return getattr(scene,'nwo_decorator_draft',None)


@lru_cache(maxsize=4)
def decode(text):return tags.decode(text)


@lru_cache(maxsize=64)
def _types(root,path,stamp):
    dependencies=[];result=points.read_types(root,path,dependencies=dependencies)
    _type_files[root,path]=tuple(dependencies)
    return result


def types(root,path):
    try:
        root=str(root);files=(Path(root)/path,*_type_files.get((root,path),()))
        def file_stamp(path):
            try:stat=path.stat();return str(path),stat.st_mtime_ns,stat.st_size
            except OSError:return str(path),None,None
        # A deleted old model must not prevent retargeting its decorator_set
        # to a different, valid model. Re-read the reference on either change.
        stamp=tuple(file_stamp(f) for f in files)
        return _types(root,path,stamp)
    except (OSError,ValueError,RuntimeError):return ()


def changed(self=None,context=None,*,scene=None,object_ids=None,authored=False,brush_stroke=False):
    if _loading:return
    from ..game_view_sapien_decorators import changed as notify
    notify(self,context,scene=scene,object_ids=object_ids,authored=authored,brush_stroke=brush_stroke)


def objects(draft):return (ob for ob in mission.marker_objects(draft.collection) if ROW in ob)


def next_ids(scene,draft,uid,count,existing=b''):
    key=scene.session_uid,draft.source,uid
    floor=max(_ids.get(key,0),int(np.frombuffer(existing,dtype='<u4').max(initial=0)))
    if floor+count>=0x80000000:raise ValueError('This decorator set exhausted its point identities. Reload Set Dressing.')
    _ids[key]=floor+count
    return np.arange(floor+1,floor+count+1,dtype='<u4').tobytes()


def matrix(scene):
    cs=CoordinateSystem.from_scene(scene.nwo)
    result=import_transform.rotation_matrix(scene.nwo).copy()
    result.resize_4x4()
    result.col[0]*=1/cs.to_world_scale;result.col[1]*=1/cs.to_world_scale;result.col[2]*=1/cs.to_world_scale
    return result


def cloud_transformed(delta):
    # Blender decomposes the assigned matrix into object transforms before
    # sampling it again. Treat its float32 rotation roundoff consistently.
    return any(abs(delta[r][c] - (1. if r == c else 0.)) > 1e-5 for r in range(4) for c in range(4))


def attribute(cloud,name,kind):
    attr=cloud.attributes.get(name)
    if attr is None:attr=cloud.attributes.new(name,kind,'POINT')
    if attr.data_type!=kind or attr.domain!='POINT':raise ValueError('Restore the decorator point attribute '+name+'.')
    return attr


def read_attribute(cloud,name,prop,width,dtype=np.float32):
    attr=cloud.attributes.get(name)
    if attr is None or attr.domain!='POINT':raise ValueError('Restore the decorator point attribute '+name+'.')
    data=np.empty(len(cloud.points)*width,dtype=dtype);attr.data.foreach_get(prop,data)
    return data.reshape(-1,width) if width>1 else data


def selection(ob):
    if ob.mode=='EDIT':ob.update_from_editmode()
    attr=ob.data.attributes.get('.selection')
    if attr is None:return np.ones(len(ob.data.points),dtype=bool)
    prop='value';data=np.empty(len(ob.data.points),dtype=bool if attr.data_type=='BOOLEAN' else np.float32)
    attr.data.foreach_get(prop,data)
    return data!=0


def sparse_cloud_indices(previous, row):
    """Find the Blender slots that need rewriting, including moved IDs and new points."""
    count = len(row.ids) // 4
    shared = min(count, len(previous.ids) // 4)
    limit = min(128, count // 32)
    if not limit or count - shared > limit:
        return None
    # Paint appends and tail removals preserve every earlier record.
    if ((row.rows.startswith(previous.rows) and row.ids.startswith(previous.ids))
            or (previous.rows.startswith(row.rows) and previous.ids.startswith(row.ids))):
        return np.arange(shared, count)
    wire = np.dtype(f'V{points.WIRE.itemsize}')
    different = np.frombuffer(previous.rows, wire, shared) != np.frombuffer(row.rows, wire, shared)
    different |= np.frombuffer(previous.ids, '<u4', shared) != np.frombuffer(row.ids, '<u4', shared)
    indices = np.flatnonzero(different)
    if len(indices) + count - shared > limit:
        return None
    return np.concatenate((indices, np.arange(shared, count))) if shared < count else indices


def write_cloud(ob, row, cat, root, selected=(), *, previous=None):
    cloud = ob.data
    ids = np.frombuffer(row.ids, dtype='<i4')
    sparse = None
    if (previous is not None and previous.path == row.path and len(cloud.points) == len(previous.ids) // 4
            and cloud.attributes.get(CONTACT_NORMAL) is not None and cloud.attributes.get(CONTACT_OFFSET) is not None):
        sparse = sparse_cloud_indices(previous, row)
    rows = row.rows if sparse is None else np.frombuffer(row.rows, dtype=points.WIRE)[sparse].tobytes()
    data = points.normalized(rows)
    if len(cloud.points) != len(ids):
        cloud.resize(len(ids))

    def write(name, kind, prop, values):
        slots = attribute(cloud, name, kind).data
        if sparse is None:
            slots.foreach_set(prop, np.ascontiguousarray(values).ravel())
        elif prop == 'color' and np.any((values < 0) | (values > 1)):
            # Individual RNA color assignments clamp signed quaternion channels.
            # The bulk API preserves their bits on the existing FLOAT_COLOR layer.
            colors = np.empty((len(ids), 4), dtype=np.float32)
            slots.foreach_get(prop, colors.ravel())
            colors[sparse] = values
            slots.foreach_set(prop, colors.ravel())
        else:
            for i, value in zip(sparse, values):
                setattr(slots[int(i)], prop, value.item() if values.ndim == 1 else value)

    world=points.display_positions(data,cat.group,types(root,row.path)) if row.path else data['position']
    write('position', 'FLOAT_VECTOR', 'vector', np.asarray(world, dtype=np.float32))
    write(ID, 'INT', 'value', ids if sparse is None else ids[sparse])
    write(CONTACT_OFFSET, 'FLOAT_VECTOR', 'vector', data['origin'] - data['position'])
    write(CONTACT_NORMAL, 'FLOAT_VECTOR', 'vector', data['normal'])
    tint=np.ones((len(data),4),dtype=np.float32);tint[:,:3]=data['tint']
    values={'rotation':data['rotation'],'scale':data['scale'],'tint':tint,
            'type':data['info'][:,0].astype(np.int32),'motion':data['info'][:,1].astype(np.int32),
            'ground':data['info'][:,2].astype(np.int32),'flags':data['info'][:,3].astype(np.int32)}
    for name,kind,prop,width in ATTRS:
        write('foundry_decorator_'+name, kind, prop, values[name])
    radius=np.full(len(ids),.025,dtype=np.float32)
    attribute(cloud,'radius','FLOAT').data.foreach_set('value',radius)
    selected=np.isin(ids,tuple(selected)) if len(selected) else np.zeros(len(ids), bool)
    attribute(cloud,'.selection','BOOLEAN').data.foreach_set('value',selected)
    cloud.update_tag()


def make_object(context,draft,row,cat):
    cloud=bpy.data.pointclouds.new(Path(row.path).stem or 'Decorators')
    ob=bpy.data.objects.new(cloud.name,cloud);draft.collection.objects.link(ob)
    ob[ROW]=row.uid;ob.nwo.export_this=False;ob.matrix_world=matrix(context.scene)
    write_cloud(ob,row,cat,draft.tags_root)
    return ob


def reference_cloud(source, group, metadata):
    # Only cache the immutable tag projection. Read the editable Blender
    # attributes on every sample, including the final stroke conflict check.
    key = group[80:128], metadata
    entry = _reference_clouds.get(source)
    if entry is None or entry[0] != key:
        normalized = points.normalized(source.rows, copy=False)
        positions = np.asarray(points.display_positions(normalized, group, metadata), dtype=np.float32)
        normalized.setflags(write=False)
        positions.setflags(write=False)
        entry = key, normalized, positions
        _reference_clouds[source] = entry
    return entry[1], entry[2]


def retained_points(ids, original_ids):
    """Match Blender points to original tag rows, keeping brush appends contiguous."""
    if ids.startswith(original_ids) or original_ids.startswith(ids):
        prefix = slice(0, min(len(ids), len(original_ids)) // 4)
        return prefix, prefix
    keys = np.frombuffer(ids, dtype='<u4')
    original = np.frombuffer(original_ids, dtype='<u4')
    order = np.argsort(original)
    where = np.searchsorted(original, keys, sorter=order)
    current = np.flatnonzero(where < len(original))
    old = order[where[current]]
    match = original[old] == keys[current]
    return current[match], old[match]


class StrokeSnapshot:
    """Keep a stroke's actual Blender inputs so release can compare them directly."""
    # ID, position, contact offset and normal, plus the editable point fields.
    bytes_per_point = 4 * (10 + sum(width for _, _, _, width in ATTRS))

    def __init__(self):
        self.remaining = 32 * 1024 * 1024
        self.sets = {}

    def sample(self, ob, source, cat, scene, root, metadata):
        cloud = ob.data
        frame = matrix(scene).inverted() @ ob.matrix_world
        key = (scene.session_uid, ob.session_uid, cloud.session_uid, len(cloud.points), root,
               cat.group[80:128], tuple(tuple(row) for row in frame), metadata,
               cloud.attributes.get(CONTACT_OFFSET) is not None, cloud.attributes.get(CONTACT_NORMAL) is not None)
        previous = self.sets.get(source.uid)
        if previous is not None:
            original, inputs, fields, result = previous
            if original is source and inputs == key:
                for name, prop, width, dtype, before in fields:
                    actual = read_attribute(cloud, name, prop, width, dtype)
                    if not np.array_equal(actual.view(np.uint32), before.view(np.uint32)):
                        break
                else:
                    return result
            return _sample_cloud(ob, source, cat, scene, metadata, read_attribute)

        if len(cloud.points) * self.bytes_per_point > self.remaining:
            return _sample_cloud(ob, source, cat, scene, metadata, read_attribute)
        fields = []
        def capture(cloud, name, prop, width, dtype=np.float32):
            values = read_attribute(cloud, name, prop, width, dtype)
            fields.append((name, prop, width, dtype, values))
            return values
        result = _sample_cloud(ob, source, cat, scene, metadata, capture)
        self.sets[source.uid] = source, key, fields, result
        self.remaining -= sum(values.nbytes for *_, values in fields)
        return result


def sample(ob,source,cat,scene,root,*,snapshot=None):
    from .decorator_geometry import is_preview
    if (ob.type!='POINTCLOUD' or ob.parent or ob.constraints or len(ob.modifiers)>1 or any(not is_preview(m) for m in ob.modifiers) or ob.animation_data
            or ob.library or ob.override_library or ob.data.users!=1 or len(ob.users_collection)!=1):
        raise ValueError(f'{ob.name}: use a local decorator point cloud without parents, constraints, modifiers or animation.')
    metadata=types(root,source.path) if source.path else ()
    if snapshot is not None:
        return snapshot.sample(ob, source, cat, scene, root, metadata)
    return _sample_cloud(ob, source, cat, scene, metadata, read_attribute)


def _sample_cloud(ob,source,cat,scene,metadata,read):
    cloud=ob.data;count=len(cloud.points)
    ids=read(cloud,ID,'value',1,np.int32).astype('<u4',copy=False).tobytes()
    same_ids = ids == source.ids
    valid_ids = source.ids_valid if same_ids else tags.valid_ids(ids)
    if not valid_ids:
        raise ValueError('Use Duplicate in the Decorators panel to copy points with new identities, or undo the point addition.')
    next_ids(scene,draft_for(scene),source.uid,0,ids)
    current_indices, source_indices = (slice(None), slice(None)) if same_ids else retained_points(ids, source.ids)
    changed = np.ones(count, dtype=bool)
    changed[current_indices] = False
    normalized,original_world=reference_cloud(source,cat.group,metadata)
    values={name:read(cloud,'foundry_decorator_'+name,prop,width,np.int32 if kind=='INT' else np.float32)
            for name,kind,prop,width in ATTRS}
    original_offset=normalized['origin']-normalized['position']
    def contact(name, expected, default):
        if cloud.attributes.get(name):
            return read(cloud,name,'vector',3)
        # Older Blender clouds can predate the explicit support attributes.
        if same_ids:
            return expected
        result = np.empty((count,3), dtype=np.float32)
        result[:] = default
        result[current_indices] = expected[source_indices]
        return result
    contact_offset=contact(CONTACT_OFFSET,original_offset,(0.,0.,0.))
    contact_normal=contact(CONTACT_NORMAL,normalized['normal'],(0.,0.,1.))
    positions=read(cloud,'position','vector',3)
    delta=matrix(scene).inverted()@ob.matrix_world
    linear=delta.to_3x3();sizes=tuple(c.length for c in linear.col)
    scale=sum(sizes)/3
    if scale<1e-6 or linear.determinant()<=0 or any(abs(v-scale)>max(1e-5,scale*1e-5) for v in sizes):
        raise ValueError('Decorator clouds require a positive uniform object scale.')
    rotation=linear*(1/scale)
    if any(abs(rotation.col[a].dot(rotation.col[b]))>1e-5 for a,b in ((0,1),(0,2),(1,2))):
        raise ValueError('Decorator clouds cannot contain shear.')
    transformed=cloud_transformed(delta)
    for actual, expected in ((positions,original_world),(values['rotation'],normalized['rotation']),
                             (values['scale'],normalized['scale']),(values['tint'][:,:3],normalized['tint']),
                             (contact_offset,original_offset),(contact_normal,normalized['normal'])):
        actual, expected = actual[current_indices], expected[source_indices]
        if not np.array_equal(actual,expected):
            different = ~((actual==expected)|(np.isnan(actual)&np.isnan(expected)))
            changed[current_indices] |= different.any(axis=1) if different.ndim==2 else different
    for name,index in (('type',0),('motion',1),('ground',2),('flags',3)):
        if np.any((values[name]<0)|(values[name]>255)):raise ValueError('Decorator type, motion, ground tint and flags must fit unsigned bytes.')
        changed[current_indices] |= values[name][current_indices] != normalized['info'][source_indices, index]
    if transformed:
        positions=np.asarray(positions,dtype=np.float64)@np.asarray(linear,dtype=np.float64).T+np.asarray(delta.translation)
        q=rotation.to_quaternion();qx,qy,qz,qw=q.x,q.y,q.z,q.w
        xyz=values['rotation'][:,:3].astype(np.float64);w=values['rotation'][:,3].astype(np.float64)
        left=np.array((qx,qy,qz));right=qw*xyz+w[:,None]*left+np.cross(left,xyz)
        values['rotation']=np.column_stack((right,qw*w-xyz@left)).astype(np.float32)
        values['scale']=values['scale']*scale;changed[:]=True
        basis=points.frame(cat.group)[1]
        contact_offset=np.linalg.solve(basis,np.asarray(linear,dtype=np.float64)@basis@contact_offset.T).T
        contact_normal=contact_normal@np.asarray(rotation,dtype=np.float64).T
    has_changes = changed.any()
    if same_ids and not has_changes:
        return source
    # Copy whole wire records so opaque bytes survive point erases and reordering.
    raw = np.frombuffer(source.rows, dtype=f'V{points.WIRE.itemsize}')
    if same_ids:
        data = raw.copy().view(points.WIRE)
    else:
        data = np.empty(count, dtype=points.WIRE)
        wire = data.view(raw.dtype)
        wire[:] = np.frombuffer(tags.point(), dtype=raw.dtype)[0]
        wire[current_indices] = raw[source_indices]
    if has_changes:
        for kind in np.unique(values['type'][changed]):
            if kind>=len(metadata) or not metadata[kind].valid:
                raise ValueError('Choose a decorator type with a valid render-model instance before editing it.')
        # Only changed points are inverted. Untouched float32 display positions
        # retain their exact source bytes, including invalid legacy metadata.
        origin=points.authored_positions(positions[changed],values['rotation'][changed],values['type'][changed],cat.group,metadata)
        data['position'][changed]=origin;data['rotation'][changed]=values['rotation'][changed]
        data['scale'][changed]=values['scale'][changed];data['tint'][changed]=values['tint'][changed,:3]
        for name,index in (('type',0),('motion',1),('ground',2),('flags',3)):data['info'][changed,index]=values[name][changed]
        data['info'][changed,3]&=253
        data['origin'][changed]=origin+contact_offset[changed];data['normal'][changed]=contact_normal[changed]
        data['cache'][changed]=-1
    return replace(source,rows=data.tobytes(),ids=ids)


def collect(context,draft,*,cache=None,changed=None,snapshot=None):
    if not draft or not draft.collection:return None
    if context.scene.library or context.scene.override_library or draft.collection.users!=2:
        raise ValueError('Use a local scene with its own decorator collection.')
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    if (cs.scale,cs.forward)!=(draft.scale,draft.forward):raise ValueError('Restore the scene units and forward axis used to load decorators.')
    context.view_layer.update()
    baseline_text,layout_text=draft.baseline,draft.layout
    before,layout=decode(baseline_text),decode(layout_text)
    collections=(draft.collection,*draft.collection.children_recursive)
    signature=(baseline_text,layout_text,tuple((c.session_uid,len(c.objects),len(c.children)) for c in collections))
    rebuild=cache is None or cache.get('signature')!=signature
    if rebuild:
        controls={}
        for ob in objects(draft):
            uid=ob[ROW]
            if uid in controls:raise ValueError('Use Duplicate Set in Decorators, or undo the cloud duplication.')
            controls[uid]=ob
        if controls.keys()!={s.uid for s in layout.sets}:raise ValueError('Use Remove Set in Decorators, or undo the cloud deletion.')
        if cache is not None:cache.update(signature=signature,controls=controls,sets={})
    else:controls=cache['controls']
    old={s.uid:s for s in before.sets};sets=[];cached=cache['sets'] if cache is not None else {}
    for item in layout.sets:
        ob=controls[item.uid]
        if not rebuild and changed is not None and ob.session_uid not in changed and item.uid in cached:
            sets.append(cached[item.uid]);continue
        if ob.get(ROW)!=item.uid or ob.users_collection[0] not in collections:
            raise ValueError('A decorator cloud left its authoring collection. Undo the change or reload Set Dressing.')
        source=old.get(item.uid,item)
        if source.path!=item.path:source=replace(source,path=item.path)
        result=sample(ob,source,layout,context.scene,draft.tags_root,snapshot=snapshot)
        cached[item.uid]=result;sets.append(result)
    after=replace(layout,sets=tuple(sets));edit=tags.Edit(before,after)
    tags.validate(edit,before)
    return edit


def live_edit(context,draft,*,cache=None,changed=None):
    edit=collect(context,draft,cache=cache,changed=changed)
    before=_saved.get(draft.source) or edit.before
    after=edit.after
    return tags.Edit(before,before if tags.same_values(before,after) else after)


def edit_for(context,path,root):
    d=draft_for(context.scene)
    if not d or not d.collection or (d.source,d.tags_root)!=(str(path),str(root)):return None
    edit=live_edit(context,d)
    return edit if edit.before is not edit.after else None


def accept_saved(scene,saved):
    if saved is None:return lambda:None
    d=draft_for(scene);previous=d.revision,d.baseline;old=_saved.get(d.source)
    d.revision,d.baseline=saved.catalog.revision,tags.encode(saved.catalog);_saved[d.source]=saved.catalog
    changed(scene=scene)
    def rollback():
        d.revision,d.baseline=previous
        if old is None:_saved.pop(d.source,None)
        else:_saved[d.source]=old
        changed(scene=scene)
    return rollback


def clear_editor(draft):
    from . import decorator_geometry
    decorator_geometry.clear_draft(draft)
    collection=draft.collection;draft.collection=None
    if collection:
        for ob in tuple(ob for ob in mission.marker_objects(collection) if ROW in ob):
            if len(ob.users_collection)==1 and not ob.library:
                cloud=ob.data;bpy.data.objects.remove(ob,do_unlink=True)
                if cloud.users==0:bpy.data.pointclouds.remove(cloud)
        if not collection.objects and not collection.children and collection.users==1:bpy.data.collections.remove(collection)
    draft.source=draft.tags_root=draft.revision=draft.baseline=draft.layout=draft.preview_status=''


def protects(context,path,root,reload=False):
    d=draft_for(context.scene)
    if not d or not d.collection or not reload and (d.source,d.tags_root)==(str(path),str(root)):return False
    try:return edit_for(context,d.source,d.tags_root) is not None
    except (ValueError,RuntimeError):return True


def reset(context,path,root,reload=False):
    d=draft_for(context.scene)
    if d and d.collection and (reload or (d.source,d.tags_root)!=(str(path),str(root))):clear_editor(d)


def layout_for(cat,baseline,previous=None):
    known={s.uid for s in baseline.sets}
    origins={s.uid:s for s in previous.sets} if previous else {}
    return replace(cat,sets=tuple(replace(s,rows=b'',ids=b'') if s.uid in known else
        replace(s,rows=origins[s.uid].rows,ids=origins[s.uid].ids) if s.uid in origins else s for s in cat.sets))


def lists(draft,cat):
    for name,entries in (('sets',cat.sets),('palette',cat.palette)):
        target=getattr(draft,name);target.clear()
        for row in entries:
            item=target.add();item.uid=row.uid;item.name=Path(row.path).stem if name=='sets' else row.name
            item.path=row.path if name=='sets' else ''
        prop='set_index' if name=='sets' else 'palette_index'
        setattr(draft,prop,min(max(0,getattr(draft,prop)),len(entries)-1))


def load(context,path,root):
    d=draft_for(context.scene)
    if d.collection and (d.source,d.tags_root)==(str(path),str(root)):return
    with read_only_tags(),ScenarioDocument(path,tags_root=root,game='reach',must_exist=True) as doc:cat=tags.catalog(doc)
    if d.collection:clear_editor(d)
    cs=CoordinateSystem.from_scene(context.scene.nwo)
    d.source,d.tags_root,d.revision=str(path),str(root),cat.revision;d.scale,d.forward=cs.scale,cs.forward
    d.baseline=tags.encode(cat);d.layout=tags.encode(layout_for(cat,cat));_saved.pop(d.source,None)
    d.layout_stamp=uuid4().hex
    collection=bpy.data.collections.new('Decorators - '+path.stem);collection[COLLECTION]=str(path)
    context.scene.collection.children.link(collection);d.collection=collection
    try:
        for row in cat.sets:make_object(context,d,row,cat);next_ids(context.scene,d,row.uid,0,row.ids)
    except Exception:clear_editor(d);raise
    lists(d,cat)
    if cat.current_set:d.set_index=next((i for i,s in enumerate(cat.sets) if s.uid==cat.current_set),d.set_index)
    if cat.current_palette:d.palette_index=next((i for i,p in enumerate(cat.palette) if p.uid==cat.current_palette),d.palette_index)
    from .decorator_brush import load_settings
    load_settings(context,cat)
    context.view_layer.update();workspaces._visibility.clear();changed(context=context)


def commit(context,after,selected=None,*,expected=None,snapshot=None,brush_stroke=False):
    global _loading
    d=draft_for(context.scene)
    edit=collect(context,d,snapshot=snapshot)
    before=_saved.get(d.source) or edit.before
    tags.validate(tags.Edit(before,after),before,d.tags_root)
    current=edit.after;prior={s.uid:s for s in current.sets}
    frame_changed=after.group[80:128]!=current.group[80:128]
    if expected is not None and not tags.same_values(current,expected):
        raise ValueError('Decorator points changed during the stroke. Start the stroke again.')
    controls={ob[ROW]:ob for ob in objects(d)}
    active=context.object;editing=active.name if active and active.mode=='EDIT' else None
    if editing:bpy.ops.object.mode_set(mode='OBJECT')
    was,_loading=_loading,True
    touched=set();metadata_before=d.layout;removed_preview=False
    try:
        present={s.uid for s in after.sets}
        for uid,ob in tuple(controls.items()):
            if uid not in present:
                from .decorator_geometry import detach
                removed_preview=detach(ob) or removed_preview
                cloud=ob.data;bpy.data.objects.remove(ob,do_unlink=True)
                if cloud.users==0:bpy.data.pointclouds.remove(cloud)
        for row in after.sets:
            if row.uid not in controls:
                controls[row.uid]=make_object(context,d,row,after);touched.add(controls[row.uid].session_uid)
            elif row!=prior[row.uid] or frame_changed:
                ob = controls[row.uid]
                transform = matrix(context.scene)
                previous = prior[row.uid] if not frame_changed and not cloud_transformed(transform.inverted() @ ob.matrix_world) else None
                write_cloud(ob, row, after, d.tags_root, selected.get(row.uid, ()) if selected else (), previous=previous)
                ob.matrix_world=transform
                touched.add(controls[row.uid].session_uid)
        metadata_after=tags.encode(layout_for(after,edit.before,decode(metadata_before)))
        if metadata_before!=metadata_after:
            d.layout=metadata_after;d.layout_stamp=uuid4().hex;lists(d,after)
        if selected:
            for ob in context.selected_objects:ob.select_set(False)
            for uid,keys in selected.items():
                ob=controls[uid];ob.select_set(True);context.view_layer.objects.active=ob
                mask=np.isin(np.frombuffer(next(s.ids for s in after.sets if s.uid==uid),dtype='<u4'),tuple(keys))
                attribute(ob.data,'.selection','BOOLEAN').data.foreach_set('value',mask)
        if editing and bpy.data.objects.get(editing)==context.object:bpy.ops.object.mode_set(mode='EDIT')
    finally:_loading=was
    from .decorator_geometry import reconcile,cleanup
    reconcile(d,after)
    if removed_preview:cleanup()
    workspaces._visibility.clear()
    changed(context=context, object_ids=touched if metadata_before == metadata_after else None,
            authored=not tags.same_values(after,current), brush_stroke=brush_stroke)


class NWO_DecoratorEntry(bpy.types.PropertyGroup):
    uid:bpy.props.StringProperty()
    path:bpy.props.StringProperty()


class NWO_DecoratorDraft(bpy.types.PropertyGroup):
    section:bpy.props.EnumProperty(name='Set Dressing',items=(('DECALS','Decals',''),('DECORATORS','Decorators',''),
        ('FLOCKS','Flocks',''),('NEUTICLES','Emitters','Edit scenario particle emitters (Sapien neuticles)'),
        ('LIGHTS','Lights','Edit scenario light volumes'), ('CUBEMAPS','Cubemaps','Edit scenario cubemap points')),default='DECALS')
    source:bpy.props.StringProperty()
    tags_root:bpy.props.StringProperty()
    revision:bpy.props.StringProperty()
    baseline:bpy.props.StringProperty()
    layout:bpy.props.StringProperty()
    layout_stamp:bpy.props.StringProperty()
    scale:bpy.props.StringProperty()
    forward:bpy.props.StringProperty()
    collection:bpy.props.PointerProperty(type=bpy.types.Collection)
    sets:bpy.props.CollectionProperty(type=NWO_DecoratorEntry)
    set_index:bpy.props.IntProperty()
    palette:bpy.props.CollectionProperty(type=NWO_DecoratorEntry)
    palette_index:bpy.props.IntProperty()
    expand_palettes:bpy.props.BoolProperty(name='Brush Palettes',default=False)
    preview_status:bpy.props.StringProperty(options={'SKIP_SAVE'})


def active_row(context,cat):
    uid=context.object.get(ROW) if context.object else None
    found=next((s for s in cat.sets if s.uid==uid),None)
    if found is not None:return found
    d=draft_for(context.scene)
    return cat.sets[d.set_index] if 0<=d.set_index<len(cat.sets) else None


def selected_keys(context,row):
    ob=context.object
    if not ob or ob.get(ROW)!=row.uid:raise ValueError('Select this decorator cloud, then select points in Edit Mode.')
    keys=np.frombuffer(row.ids,dtype='<u4')
    return set(int(v) for v in keys[selection(ob)])


class NWO_OT_EditScenarioDecorator(bpy.types.Operator):
    bl_idname='nwo.edit_scenario_decorator'
    bl_label='Edit Scenario Decorators'
    bl_options={'REGISTER','UNDO'}
    action:bpy.props.EnumProperty(items=tuple((a,label,'') for a,label in (
        ('SELECT','Select Set'),('EDIT','Edit Points'),('SET_DUPLICATE','Duplicate Set'),('SET_REMOVE','Remove Set'),
        ('SET_UP','Move Set Up'),('SET_DOWN','Move Set Down'),('CREATE','Add Point at Cursor'),
        ('DUPLICATE','Duplicate Selected Points'),('DELETE','Delete Selected Points'),('PALETTE_REMOVE','Remove Brush Palette'))))

    @classmethod
    def poll(cls,context):
        d=draft_for(context.scene)
        return workspaces.mode(context.workspace)=='DRESSING' and d and d.collection

    def execute(self,context):
        d=draft_for(context.scene)
        try:
            if (self.action.startswith('SET_') or self.action=='PALETTE_REMOVE') and context.object and context.object.mode!='OBJECT':
                raise ValueError('Exit point Edit Mode before changing decorator sets or brush palettes.')
            cat=collect(context,d).after;row=active_row(context,cat)
            if self.action.startswith('SET_') and 0<=d.set_index<len(cat.sets):row=cat.sets[d.set_index]
            if self.action=='CREATE' and 0<=d.set_index<len(cat.sets):row=cat.sets[d.set_index]
            if self.action=='PALETTE_REMOVE':
                if not 0<=d.palette_index<len(cat.palette):raise ValueError('Choose a brush palette.')
                item=cat.palette[d.palette_index]
                commit(context,replace(cat,palette=tuple(p for p in cat.palette if p.uid!=item.uid),
                                       current_palette='' if cat.current_palette==item.uid else cat.current_palette))
                return {'FINISHED'}
            if row is None:raise ValueError('Choose a decorator set.')
            if self.action in {'SELECT','EDIT'}:
                # The list explicitly chooses a set even if a different cloud
                # remains active in the viewport.
                row=cat.sets[d.set_index] if 0<=d.set_index<len(cat.sets) else row
                if context.object and context.object.mode!='OBJECT':bpy.ops.object.mode_set(mode='OBJECT')
                for ob in context.selected_objects:ob.select_set(False)
                ob=next(o for o in objects(d) if o[ROW]==row.uid)
                ob.hide_set(False);ob.select_set(True);context.view_layer.objects.active=ob
                if self.action=='EDIT':bpy.ops.object.mode_set(mode='EDIT')
                return {'FINISHED'}
            sets=list(cat.sets);index=next(i for i,s in enumerate(sets) if s.uid==row.uid);selected=None
            if self.action=='SET_REMOVE':
                sets.pop(index);after=replace(cat,sets=tuple(sets),current_set='' if cat.current_set==row.uid else cat.current_set)
            elif self.action in {'SET_UP','SET_DOWN'}:
                destination=index+(-1 if self.action=='SET_UP' else 1)
                if not 0<=destination<len(sets):return {'CANCELLED'}
                sets[index],sets[destination]=sets[destination],sets[index];after=replace(cat,sets=tuple(sets))
            elif self.action=='SET_DUPLICATE':
                copy=replace(row,uid=uuid4().hex);sets.append(copy);after=replace(cat,sets=tuple(sets),present=True)
                selected={copy.uid:copy.key_list}
            else:
                if self.action=='CREATE':
                    if not row.path:raise ValueError('Choose a decorator tag first.')
                    metadata=types(d.tags_root,row.path);kind=next((i for i,t in enumerate(metadata) if t.valid),None)
                    brush=getattr(context.scene,'nwo_decorator_brush',None)
                    if brush and brush.kind!='ALL':kind=int(brush.kind)
                    if kind is None:raise ValueError('This decorator set has no valid render-model instance.')
                    if not 0<=kind<len(metadata) or not metadata[kind].valid:raise ValueError('Choose a valid decorator type first.')
                    world=matrix(context.scene).inverted()@context.scene.cursor.location
                    pos=points.authored_positions((world,),((0.,0.,0.,1.),),(kind,),cat.group,metadata)[0]
                    data=tags.point(position=pos,kind=kind)
                    ids=next_ids(context.scene,d,row.uid,1,row.ids)
                    updated=replace(row,rows=row.rows+data,ids=row.ids+ids);selected={row.uid:tags.keys(ids)}
                else:
                    keys=selected_keys(context,row)
                    if not keys:raise ValueError('Select decorator points in Edit Mode.')
                    mask=np.isin(np.frombuffer(row.ids,dtype='<u4'),tuple(keys))
                    raw=np.frombuffer(row.rows,dtype=points.WIRE)
                    if self.action=='DELETE':
                        updated=replace(row,rows=raw[~mask].tobytes(),ids=np.frombuffer(row.ids,dtype='<u4')[~mask].tobytes())
                    else:
                        ids=next_ids(context.scene,d,row.uid,int(mask.sum()),row.ids)
                        updated=replace(row,rows=row.rows+raw[mask].tobytes(),ids=row.ids+ids);selected={row.uid:tags.keys(ids)}
                sets[index]=updated;after=replace(cat,sets=tuple(sets),present=True)
            commit(context,after,selected)
            if self.action=='SET_DUPLICATE':d.set_index=len(sets)-1
            elif self.action in {'SET_UP','SET_DOWN'}:d.set_index=destination
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_ScenarioDecoratorTag(bpy.types.Operator):
    bl_idname='nwo.scenario_decorator_tag'
    bl_label='Choose Decorator Set Tag'
    bl_options={'UNDO'}
    replace_selected:bpy.props.BoolProperty(default=False,options={'HIDDEN'})
    uid:bpy.props.StringProperty(options={'HIDDEN'})
    source:bpy.props.StringProperty(options={'HIDDEN'})
    filepath:bpy.props.StringProperty(subtype='FILE_PATH')
    filter_glob:bpy.props.StringProperty(default='*.decorator_set',options={'HIDDEN'})

    def invoke(self,context,event):
        d=draft_for(context.scene);self.source=d.source
        if context.object and context.object.mode!='OBJECT':
            self.report({'WARNING'},'Exit point Edit Mode before changing decorator tags.');return {'CANCELLED'}
        if self.replace_selected:
            if not 0<=d.set_index<len(d.sets):return {'CANCELLED'}
            self.uid=d.sets[d.set_index].uid
        self.filepath=str(Path(d.tags_root))+'\\';context.window_manager.fileselect_add(self);return {'RUNNING_MODAL'}

    def execute(self,context):
        d=draft_for(context.scene)
        try:
            if context.object and context.object.mode!='OBJECT':raise ValueError('Exit point Edit Mode before changing decorator tags.')
            if d.source!=self.source:raise ValueError('The scenario changed while the tag browser was open.')
            path=Path(self.filepath).absolute();root=Path(d.tags_root).absolute()
            name=tags.tag_path(path.relative_to(root).as_posix())
            if not path.is_file():raise ValueError('The selected decorator set is missing.')
            cat=collect(context,d).after;sets=list(cat.sets)
            if self.replace_selected:
                index=next((i for i,s in enumerate(sets) if s.uid==self.uid),None)
                if index is None:raise ValueError('The decorator set changed while the tag browser was open.')
                sets[index]=replace(sets[index],path=name)
            else:sets.append(tags.Set(uuid4().hex,name))
            commit(context,replace(cat,sets=tuple(sets),present=True))
            if not self.replace_selected:d.set_index=len(sets)-1
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DuplicateScenarioDecoratorMove(bpy.types.Macro):
    bl_idname='nwo.duplicate_scenario_decorator_move'
    bl_label='Duplicate Decorator Points'
    bl_description='Duplicate selected decorator points with new identities, then move them'
    bl_options={'REGISTER','UNDO'}

    @classmethod
    def poll(cls,context):
        ob=context.object
        return bool(ob and ob.type=='POINTCLOUD' and ob.mode=='EDIT' and ROW in ob
                    and workspaces.mode(context.workspace)=='DRESSING')


@lru_cache(maxsize=64)
def type_choice_items(entries):return [(str(i),name,'Decorator type '+str(i),i+1) for i,name,valid in entries if valid] or [('NONE','No valid decorator types','',0)]


def type_choices(self,context):
    d=draft_for(context.scene)
    if not d:return type_choice_items(())
    uid=context.object.get(ROW) if context.object else None
    row=next((s for s in d.sets if s.uid==uid),None)
    if row is None and 0<=d.set_index<len(d.sets):row=d.sets[d.set_index]
    return type_choice_items(tuple((i,t.name,t.valid) for i,t in enumerate(types(d.tags_root,row.path)))) if row else type_choice_items(())


class NWO_OT_DecoratorPointProperties(bpy.types.Operator):
    bl_idname='nwo.decorator_point_properties'
    bl_label='Edit Selected Decorators'
    bl_options={'REGISTER','UNDO'}
    kind:bpy.props.EnumProperty(name='Type',items=type_choices)
    rotation:bpy.props.FloatVectorProperty(name='Rotation',size=3,subtype='EULER')
    scale:bpy.props.FloatProperty(name='Scale',default=1.,min=.00001)
    tint:bpy.props.FloatVectorProperty(name='Tint',size=3,subtype='COLOR',default=(1.,1.,1.),min=0.,max=1.)
    motion:bpy.props.FloatProperty(name='Motion',min=0.,max=1.,subtype='FACTOR')
    ground:bpy.props.FloatProperty(name='Ground Tint',min=0.,max=1.,subtype='FACTOR')
    apply_type:bpy.props.BoolProperty(name='Type',default=False)
    apply_rotation:bpy.props.BoolProperty(name='Rotation',default=False)
    apply_scale:bpy.props.BoolProperty(name='Scale',default=True)
    apply_tint:bpy.props.BoolProperty(name='Tint',default=False)
    apply_motion:bpy.props.BoolProperty(name='Motion',default=False)
    apply_ground:bpy.props.BoolProperty(name='Ground Tint',default=False)

    def invoke(self,context,event):
        try:
            cat=collect(context,draft_for(context.scene)).after;row=active_row(context,cat)
            if row is None:raise ValueError('Select a decorator cloud.')
            keys=selected_keys(context,row)
            if not keys:raise ValueError('Select decorator points in Edit Mode.')
            data=points.normalized(row.rows)[next(i for i,k in enumerate(row.key_list) if k in keys)]
            choice=str(int(data['info'][0]))
            self.kind=choice if any(item[0]==choice for item in type_choices(self,context)) else type_choices(self,context)[0][0]
            x,y,z,w=data['rotation'];self.rotation=Quaternion((w,x,y,z)).to_euler()
            self.scale=float(data['scale']);self.tint=data['tint'];self.motion=data['info'][1]/255;self.ground=data['info'][2]/255
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=380)

    def draw(self,context):
        self.layout.label(text='Apply checked properties to selected points')
        for flag,name in (('type','kind'),('rotation','rotation'),('scale','scale'),('tint','tint'),('motion','motion'),('ground','ground')):
            row=self.layout.row();row.prop(self,'apply_'+flag,text='');sub=row.column();sub.enabled=getattr(self,'apply_'+flag);sub.prop(self,name)

    def execute(self,context):
        from mathutils import Euler
        d=draft_for(context.scene)
        try:
            cat=collect(context,d).after;row=active_row(context,cat)
            if row is None:raise ValueError('Select a decorator cloud.')
            selected=selected_keys(context,row)
            q=Euler(self.rotation).to_quaternion();rotation=(q.x,q.y,q.z,q.w)
            rows=bytearray(row.rows)
            if self.apply_type and self.kind=='NONE':raise ValueError('Choose a decorator type with a valid render-model instance.')
            options={k:v for k,v in (('kind',int(self.kind) if self.apply_type else None),('rotation',rotation if self.apply_rotation else None),
                ('scale',self.scale if self.apply_scale else None),('tint',self.tint if self.apply_tint else None),
                ('motion',round(self.motion*255) if self.apply_motion else None),('ground',round(self.ground*255) if self.apply_ground else None)) if v is not None}
            for i,key in enumerate(row.key_list):
                if key in selected:rows[i*80:(i+1)*80]=tags.point(row.rows[i*80:(i+1)*80],**options)
            after=replace(cat,sets=tuple(replace(s,rows=bytes(rows)) if s.uid==row.uid else s for s in cat.sets))
            commit(context,after,{row.uid:selected})
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


@lru_cache(maxsize=32)
def palette_choice_items(entries):return [('NONE','None','')]+[(uid,name,name) for uid,name in entries]


def palette_choices(self,context):
    d=draft_for(context.scene)
    return palette_choice_items(tuple((s.uid,s.name) for s in d.sets) if d else ())


class NWO_OT_DecoratorBrushPalette(bpy.types.Operator):
    bl_idname='nwo.decorator_brush_palette'
    bl_label='Decorator Brush Palette'
    bl_options={'REGISTER','UNDO'}
    create:bpy.props.BoolProperty(default=True,options={'HIDDEN'})
    uid:bpy.props.StringProperty(options={'HIDDEN'})
    palette_name:bpy.props.StringProperty(name='Name',default='new_brush')
    __annotations__.update({name:prop for i in range(8) for name,prop in (
        ('set_'+str(i),bpy.props.EnumProperty(name='Set '+str(i+1),items=palette_choices)),
        ('weight_'+str(i),bpy.props.IntProperty(name='Weight',min=0,max=32767,default=100 if i==0 else 0)))})

    def invoke(self,context,event):
        if context.object and context.object.mode!='OBJECT':
            self.report({'WARNING'},'Exit point Edit Mode before changing brush palettes.');return {'CANCELLED'}
        d=draft_for(context.scene)
        try:cat=collect(context,d).after
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        if not self.create:
            if not 0<=d.palette_index<len(cat.palette):return {'CANCELLED'}
            p=cat.palette[d.palette_index];self.uid=p.uid;self.palette_name=p.name
            for i,(uid,weight) in enumerate(zip(p.sets,p.weights)):
                setattr(self,'set_'+str(i),uid if any(s.uid==uid for s in cat.sets) else 'NONE');setattr(self,'weight_'+str(i),weight)
        return context.window_manager.invoke_props_dialog(self,width=420)

    def draw(self,context):
        self.layout.prop(self,'palette_name')
        for i in range(8):
            row=self.layout.row(align=True);row.prop(self,'set_'+str(i),text='');row.prop(self,'weight_'+str(i),text='Weight')

    def execute(self,context):
        d=draft_for(context.scene)
        try:
            if context.object and context.object.mode!='OBJECT':raise ValueError('Exit point Edit Mode before changing brush palettes.')
            cat=collect(context,d).after
            refs=tuple(getattr(self,'set_'+str(i)) for i in range(8))
            palette=tags.Palette(uuid4().hex if self.create else self.uid,self.palette_name,tuple('' if k=='NONE' else k for k in refs),
                                 tuple(getattr(self,'weight_'+str(i)) for i in range(8)))
            if not self.create and not any(p.uid==self.uid for p in cat.palette):raise ValueError('This brush palette no longer exists.')
            entries=(*cat.palette,palette) if self.create else tuple(palette if p.uid==self.uid else p for p in cat.palette)
            commit(context,replace(cat,palette=entries,present=True))
            if self.create:d.palette_index=len(entries)-1
        except (OSError,ValueError,RuntimeError) as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}
        return {'FINISHED'}


class NWO_UL_ScenarioDecorators(bpy.types.UIList):
    def draw_item(self,context,layout,data,item,icon,active_data,active_propname,index):layout.label(text=item.name,icon='POINTCLOUD_DATA')


class NWO_PT_ScenarioDecoratorInspector(bpy.types.Panel):
    bl_label='Decorators';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category=workspaces.INSPECTOR_TAB

    @classmethod
    def poll(cls,context):return workspaces.mode(context.workspace)=='DRESSING' and context.object and ROW in context.object

    def draw(self,context):
        d=draft_for(context.scene);ob=context.object
        row=next((s for s in d.sets if s.uid==ob.get(ROW)),None) if d else None
        if row is None:return
        self.layout.label(text=Path(row.path).stem,icon='POINTCLOUD_DATA')
        self.layout.operator('nwo.decorator_point_properties',text='Edit Selected Points')
        row=self.layout.row(align=True)
        row.operator('nwo.project_selected_decorators',text='Drop to Floor',icon='TRIA_DOWN').operation='DROP'
        row.operator('nwo.project_selected_decorators',text='Raise to Floor',icon='TRIA_UP').operation='RAISE'
        if ob.mode=='EDIT':self.layout.prop(context.scene.nwo_decorator_brush,'distance')
        self.layout.operator('nwo.project_selected_decorators',text='Reapply Type Settings').operation='REAPPLY'
        self.layout.label(text='Select and move points in Edit Mode.')
        self.layout.label(text='Object transforms move the entire set.')
        self.layout.prop(ob,'location');self.layout.prop(ob,'rotation_euler')


class NWO_OT_RetryDecoratorSync(bpy.types.Operator):
    bl_idname = 'nwo.retry_decorator_sync'
    bl_label = 'Retry Decorator Sync'
    bl_description = 'Apply the current Blender decorator draft to Sapien again'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.authoring_busy:
            return False
        if getattr(controller.state.get('decorators'),'held_resource',False):
            return False
        result = controller.readiness.features.get('decorators')
        return bool(result and result.phase in {Phase.PENDING, Phase.CONFLICT})

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).decorators.restore()
        return {'FINISHED'}


class NWO_OT_RebuildDecoratorCache(bpy.types.Operator):
    bl_idname = 'nwo.rebuild_decorator_cache'
    bl_label = 'Rebuild Active Decorator Cache'
    bl_description = 'Rebuild the active structure BSPs from the Blender decorator draft in Sapien Live View'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        draft = draft_for(context.scene)
        if (controller and draft and draft.collection
                and Path(draft.source) == controller.root / controller.source and controller.decorators.can_rebuild()):
            return True
        cls.poll_message_set('Wait for the decorator draft to sync in Sapien Live View.')
        return False

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).decorators.queue_rebuild()
        return {'FINISHED'}


class NWO_OT_CancelDecoratorCache(bpy.types.Operator):
    bl_idname = 'nwo.cancel_decorator_cache'
    bl_label = 'Cancel Decorator Rebuild'
    bl_description = 'Cancel before the rebuilt cache is published in Sapien'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        return bool(controller and controller.decorators.rebuild_cancel is not None)

    def execute(self, context):
        from .ai_authoring import live_controller
        live_controller(context).decorators.cancel_rebuild()
        return {'FINISHED'}


def draw(layout,context):
    from .ai_authoring import live_controller
    from . import decorator_build
    d=draft_for(context.scene)
    if not d or not d.collection:layout.label(text='Open a scenario to edit decorators.');return
    box=layout.box();box.label(text='Decorator Sets',icon='OUTLINER_DATA_POINTCLOUD')
    if NWO_OT_RetryDecoratorSync.poll(context):
        box.operator('nwo.retry_decorator_sync',icon='FILE_REFRESH')
    if controller := live_controller(context):
        sampler = controller.decorators
        if sampler.rebuild_cancel is None:
            box.operator('nwo.rebuild_decorator_cache', icon='FILE_REFRESH')
        else:
            row = box.row()
            row.enabled = not sampler.rebuild_cancel.is_set()
            row.operator('nwo.cancel_decorator_cache', icon='X')
        if sampler.rebuild_warning:
            for index, line in enumerate(wrap(sampler.rebuild_warning, 52)):
                box.label(text=line, icon='ERROR' if index == 0 else 'BLANK1')
    decorator_build.draw(box)
    box.template_list('NWO_UL_ScenarioDecorators','sets',d,'sets',d,'set_index',rows=4)
    row=box.row(align=True);row.operator('nwo.scenario_decorator_tag',text='Add Tag',icon='ADD')
    row.enabled=not context.object or context.object.mode=='OBJECT'
    row.operator('nwo.scenario_decorator_tag',text='',icon='FILE_FOLDER').replace_selected=True
    row.operator('nwo.edit_scenario_decorator',text='',icon='REMOVE').action='SET_REMOVE'
    row.operator('nwo.edit_scenario_decorator',text='',icon='TRIA_UP').action='SET_UP'
    row.operator('nwo.edit_scenario_decorator',text='',icon='TRIA_DOWN').action='SET_DOWN'
    row=box.row(align=True);row.operator('nwo.edit_scenario_decorator',text='Select Set').action='SELECT'
    row.operator('nwo.edit_scenario_decorator',text='Edit Points',icon='EDITMODE_HLT').action='EDIT'
    row=box.row();row.enabled=not context.object or context.object.mode=='OBJECT'
    row.operator('nwo.edit_scenario_decorator',text='Duplicate Set',icon='DUPLICATE').action='SET_DUPLICATE'
    row=box.row(align=True);row.operator('nwo.edit_scenario_decorator',text='Add at Cursor',icon='ADD').action='CREATE'
    row.operator('nwo.edit_scenario_decorator',text='Duplicate Points',icon='DUPLICATE').action='DUPLICATE'
    row=box.row(align=True);row.operator('nwo.decorator_point_properties',text='Edit Selected')
    row.operator('nwo.edit_scenario_decorator',text='Delete Points',icon='TRASH').action='DELETE'
    from . import decorator_geometry
    decorator_geometry.draw(box,context,d)
    box=layout.box();box.prop(d,'expand_palettes',icon='TRIA_DOWN' if d.expand_palettes else 'TRIA_RIGHT',emboss=False)
    box.enabled=not context.object or context.object.mode=='OBJECT'
    brush=getattr(context.scene,'nwo_decorator_brush',None)
    if d.expand_palettes or brush and brush.source=='PALETTE':
        box.template_list('NWO_UL_ScenarioDecorators','brushes',d,'palette',d,'palette_index',rows=2)
        row=box.row(align=True);row.operator('nwo.decorator_brush_palette',text='Add',icon='ADD').create=True
        row.operator('nwo.decorator_brush_palette',text='Edit',icon='GREASEPENCIL').create=False
        row.operator('nwo.edit_scenario_decorator',text='',icon='REMOVE').action='PALETTE_REMOVE'
    from . import decorator_brush
    decorator_brush.draw(layout,context)


classes=(NWO_DecoratorEntry,NWO_DecoratorDraft,NWO_OT_EditScenarioDecorator,NWO_OT_ScenarioDecoratorTag,NWO_OT_DuplicateScenarioDecoratorMove,
         NWO_OT_DecoratorPointProperties,NWO_OT_DecoratorBrushPalette,NWO_OT_RetryDecoratorSync,
         NWO_OT_RebuildDecoratorCache,NWO_OT_CancelDecoratorCache,
         NWO_UL_ScenarioDecorators,NWO_PT_ScenarioDecoratorInspector)


def register():
    for cls in classes:bpy.utils.register_class(cls)
    NWO_OT_DuplicateScenarioDecoratorMove.define('NWO_OT_edit_scenario_decorator').properties.action='DUPLICATE'
    NWO_OT_DuplicateScenarioDecoratorMove.define('TRANSFORM_OT_translate')
    keyconfig=bpy.context.window_manager.keyconfigs.addon
    if keyconfig:
        km=keyconfig.keymaps.new(name='Point Cloud',space_type='EMPTY')
        _keymaps.append((km,km.keymap_items.new('nwo.duplicate_scenario_decorator_move','D','PRESS',shift=True)))
    bpy.types.Scene.nwo_decorator_draft=bpy.props.PointerProperty(type=NWO_DecoratorDraft)
    from . import decorator_brush
    decorator_brush.register()
    from . import decorator_geometry
    decorator_geometry.register()
    from . import decorator_build
    decorator_build.register()


def unregister():
    _reference_clouds.clear()
    from . import decorator_build
    decorator_build.unregister()
    from . import decorator_geometry
    decorator_geometry.unregister()
    from . import decorator_brush
    decorator_brush.unregister()
    for km,item in _keymaps:km.keymap_items.remove(item)
    _keymaps.clear()
    del bpy.types.Scene.nwo_decorator_draft
    for cls in reversed(classes):bpy.utils.unregister_class(cls)
    _saved.clear();_ids.clear();_type_files.clear();decode.cache_clear();_types.cache_clear();type_choice_items.cache_clear();palette_choice_items.cache_clear()
