"""Read-only Blender followers for transient characters and vehicles."""
from pathlib import Path, PureWindowsPath
from dataclasses import dataclass, field
import time

import bpy
from bpy.app.handlers import persistent

from ..coordinate_system import CoordinateSystem
from ..game import runtime_objects,runtime_ai
from ..game.game_view_performance import WorkBudget
from . import haloscript_dropped

_tracker=None
_status=''


@dataclass
class PendingApply:
    snapshot: object
    cursor: int = 0
    wanted: set = field(default_factory=set)
    counts: list = field(default_factory=lambda:[0,0])
    ai_counts: list = field(default_factory=lambda:[0,0])
    geometry_budget: int = 1
    deletions: object = None
    delete_cursor: int = 0


def alive(marker):
    try:return bool(marker.as_pointer())
    except ReferenceError:return False


def collection_alive(collection):
    try:return collection is not None and bool(collection.as_pointer())
    except ReferenceError:return False


def prune_collections(collections,*,generated=False):
    remaining=[c for c in collections if collection_alive(c)]
    changed=True
    while changed:
        changed=False
        for collection in tuple(reversed(remaining)):
            owned=collection.get('runtime_ai_generated') if generated else collection.get('runtime_owner')
            if owned and not collection.objects and not collection.children:
                bpy.data.collections.remove(collection);remaining.remove(collection);changed=True
    return remaining


class Tracker:
    def __init__(self,context,session):
        runtime_objects.binding(session)
        self.session,self.scene,self.window,self.layer=session,context.scene,context.window,context.view_layer
        self.binding=None;self.future=None;self.next_read=0;self.markers={};self.collection=None
        self.counts=(0,0);self.geometry_failed=set()
        self.ai_collections={};self.ai_parents={};self.ai_generated=[];self.ai_counts=(0,0)
        self.ai_catalog=None;self.ai_matches={}
        self.ai_reachable=set()
        self.pending_apply=None
        self.graph_cost=.001
        self.playing = False

    def clear(self):
        if self.future is not None:self.future.cancel()
        self.future=None
        self.pending_apply=None
        self.graph_cost=.001
        for marker in tuple(self.markers.values()):
            if alive(marker) and marker.nwo.get('runtime_owner')==str(self.session.pid):
                bpy.data.objects.remove(marker,do_unlink=True)
        self.markers.clear()
        prune_collections(self.ai_collections.values())
        prune_collections(self.ai_generated,generated=True)
        self.ai_collections.clear();self.ai_parents.clear();self.ai_generated.clear()
        self.ai_catalog=None;self.ai_matches.clear()
        self.ai_reachable.clear()
        if collection_alive(self.collection) and not self.collection.all_objects:
            bpy.data.collections.remove(self.collection)
        self.collection=None

    def generic_collection(self):
        if not collection_alive(self.collection):
            self.collection=bpy.data.collections.new('Runtime Objects')
            self.collection['runtime_owner']=str(self.session.pid)
            if self.binding and self.binding[1] and getattr(self.session, 'project_path', ''):
                source = Path(self.binding[1][0]).with_suffix('.scenario')
                self.collection['foundry_runtime_scenario'] = str(Path(self.session.project_path, 'tags', source))
            self.scene.collection.children.link(self.collection)
        elif self.collection.name not in self.scene.collection.children:
            self.scene.collection.children.link(self.collection)
        return self.collection

    def ai_collection(self,context,membership,catalog):
        if self.ai_catalog is not catalog:
            self.ai_catalog=catalog;self.ai_matches.clear()
        identity=(membership.squad,membership.squad_name,membership.subgroup,
                  membership.encounter,membership.encounter_name,membership.authored)
        if identity not in self.ai_matches:
            self.ai_matches[identity]=runtime_ai.resolve(catalog,membership) if catalog is not None else None
        group=self.ai_matches[identity]
        key=group.id if group is not None else ''
        collection=self.ai_collections.get(key)
        parent=self.ai_parents.get(key)
        if (not collection_alive(collection) or not collection_alive(parent) or parent not in self.ai_reachable
                or collection.name not in parent.children):
            previous=parent
            if group is not None:
                from .scenario.ai import ensure_collections
                groups,created,_=ensure_collections(context,catalog,group_ids={group.id},runtime=True)
                self.ai_generated.extend(created);parent=groups[group.id]
                self.ai_reachable.update(created);self.ai_reachable.add(parent)
            else:parent=self.generic_collection()
            if not collection_alive(collection):
                collection=bpy.data.collections.new('Live Actors' if group is not None else 'Unassigned AI')
                collection['runtime_owner']=str(self.session.pid)
                collection['runtime_ai_parent']=key
            if collection.name not in parent.children:parent.children.link(collection)
            if (previous!=parent and collection_alive(previous) and collection.name in previous.children):
                previous.children.unlink(collection)
            self.ai_collections[key]=collection;self.ai_parents[key]=parent
        return collection,group

    def represented(self):
        from . import game_view,haloscript_transform
        handles=set()
        view=game_view._live
        if (view is not None and view.session is self.session and view.scene==self.scene and view.edits is not None
                and (getattr(view,'connections',self.binding[0]),getattr(view,'map',self.binding[1]))==self.binding):
            handles.update(b.handle for b in view.edits.bindings.values() if b.handle!=0xffffffff
                           and not b.recovering and not getattr(b,'blocked',''))
        for link in haloscript_dropped._links:
            if (link.stream.session is self.session and link.scene==self.scene
                    and (link.stream.target.connections,link.stream.target.context)==self.binding):
                handles.add(link.stream.target.entry[1])
        resources=haloscript_transform.active()
        if resources is not None and resources.scene==self.scene and resources.follow:
            handles.update(link.stream.target.entry[1] for link in resources.follow.links
                           if link.stream.session is self.session
                           and (link.stream.target.connections,link.stream.target.context)==self.binding)
        return handles

    def apply(self,context,snapshot,*,budget=None,allow_geometry=True):
        if snapshot.binding!=runtime_objects.binding(self.session):
            self.pending_apply=None
            return True
        if self.binding!=snapshot.binding:
            self.clear();self.binding=snapshot.binding
        if self.pending_apply is None or self.pending_apply.snapshot is not snapshot:
            self.pending_apply=PendingApply(snapshot)
        work=self.pending_apply
        self.ai_reachable=set(self.scene.collection.children_recursive)
        owned=[c for c in (self.collection,*self.ai_collections.values()) if collection_alive(c)]
        memberships={}
        for collection in owned:
            for marker in collection.objects:memberships.setdefault(marker.session_uid,[]).append(collection)
        represented=self.represented();wanted=work.wanted
        wm=context.window_manager
        counts=work.counts
        ai_counts=work.ai_counts
        convention=CoordinateSystem.from_scene(haloscript_dropped.utils.get_scene_props())
        changed=False
        reserved=False
        def take():
            nonlocal reserved
            if budget is None:return True
            if changed and not reserved:
                budget.reserve(self.graph_cost);reserved=True
            return budget.take()
        for obj in snapshot.objects[work.cursor:]:
            if not take():break
            work.cursor+=1
            counts[0 if obj.kind=='CHARACTER' else 1]+=1
            if (obj.kind=='CHARACTER' and not wm.nwo_game_view_runtime_characters
                    or obj.kind=='VEHICLE' and not wm.nwo_game_view_runtime_vehicles):continue
            if obj.handle in represented:continue
            # The existing bridge reads root poses. Seated/attached units are
            # represented by their tracked vehicle until a world-pose reader
            # is available; never interpret a parent-relative pose as world.
            if obj.parent!=0xffffffff:continue
            identity=(obj.handle,obj.tag);wanted.add(identity)
            if obj.ai is not None:
                target,group=self.ai_collection(context,obj.ai,snapshot.ai_catalog)
                ai_counts[0 if group is not None else 1]+=1
            else:target,group=self.generic_collection(),None
            marker=self.markers.get(identity)
            if marker is None or not alive(marker):
                name=f'{PureWindowsPath(obj.definition).stem} [{obj.handle:08X}]'
                marker=bpy.data.objects.new(name,None);target.objects.link(marker)
                marker.empty_display_type='ARROWS';marker.empty_display_size=convention.distance(.2,world_units=True)
                marker.nwo.marker_type=haloscript_dropped.haloscript_transform.GAME_INSTANCE
                marker.nwo.marker_game_instance_tag_name=obj.definition;marker.nwo.export_this=False
                marker.nwo['runtime_owner']=str(self.session.pid)
                marker.nwo['runtime_handle']=f'{obj.handle:08X}';marker.nwo['runtime_tag']=f'{obj.tag:08X}'
                marker.nwo['runtime_kind']=obj.kind;marker.nwo['runtime_read_only']=True
                marker.lock_location=marker.lock_rotation=marker.lock_scale=(True,True,True)
                self.markers[identity]=marker
                changed=True
            current=memberships.get(marker.session_uid,())
            if target not in current and marker.name not in target.objects:target.objects.link(marker);changed=True
            for previous in current:
                if previous!=target:previous.objects.unlink(marker);changed=True
            if obj.ai is not None:
                labels=[obj.ai.encounter_name,obj.ai.squad_name]
                if group is not None and group.kind in {'CELL','FIRETEAM'}:labels.append(group.name)
                values={'runtime_ai_actor':f'{obj.ai.actor:08X}','runtime_ai_group':group.id if group is not None else '',
                    'runtime_ai_source':group.source if group is not None else '',
                    'runtime_ai_label':' / '.join(filter(None,labels)) or 'No authored squad',
                    'runtime_ai_kind':group.kind if group is not None else 'UNASSIGNED'}
                for key,value in values.items():
                    if marker.nwo.get(key)!=value:marker.nwo[key]=value;changed=True
            else:
                for key in ('runtime_ai_actor','runtime_ai_group','runtime_ai_source','runtime_ai_label','runtime_ai_kind'):
                    if key in marker.nwo:marker.nwo.pop(key);changed=True
            matrix=haloscript_dropped.pose_matrix(obj.pose,convention)
            if marker.matrix_world!=matrix:marker.matrix_world=matrix;changed=True
            if marker.instance_collection is not None:
                kind='COLLECTION' if wm.nwo_game_view_runtime_geometry else 'NONE'
                if marker.instance_type!=kind:marker.instance_type=kind;changed=True
            if (allow_geometry and wm.nwo_game_view_runtime_geometry and marker.instance_collection is None
                    and obj.definition not in self.geometry_failed and work.geometry_budget):
                work.geometry_budget-=1
                selected,active=tuple(context.selected_objects),context.view_layer.objects.active
                try:haloscript_dropped.import_geometry(context,marker,())
                except Exception:self.geometry_failed.add(obj.definition)
                finally:
                    for ob in context.selected_objects:ob.select_set(False)
                    for ob in selected:
                        if alive(ob) and ob.name in context.view_layer.objects:ob.select_set(True)
                    context.view_layer.objects.active=active if active is not None and alive(active) else None
        # A truncated snapshot cannot prove that an unseen object was deleted.
        if work.cursor<len(snapshot.objects):
            if changed:self.update_layer()
            return False
        if work.deletions is None:work.deletions=tuple(self.markers)
        for identity in work.deletions[work.delete_cursor:]:
            if not take():break
            work.delete_cursor+=1
            marker=self.markers[identity]
            kind=marker.nwo.get('runtime_kind') if alive(marker) else ''
            filtered=(kind=='CHARACTER' and not wm.nwo_game_view_runtime_characters
                      or kind=='VEHICLE' and not wm.nwo_game_view_runtime_vehicles)
            if identity not in wanted and (not snapshot.truncated or identity[0] in represented or filtered):
                if alive(marker):bpy.data.objects.remove(marker,do_unlink=True)
                del self.markers[identity]
                changed=True
        if work.delete_cursor<len(work.deletions):
            if changed:self.update_layer()
            return False
        prune_collections(self.ai_collections.values())
        self.ai_generated=prune_collections(self.ai_generated,generated=True)
        self.counts=tuple(counts);self.ai_counts=tuple(ai_counts)
        if changed:self.update_layer()
        self.pending_apply=None
        return True

    def update_layer(self):
        began=time.perf_counter()
        self.layer.update()
        self.graph_cost=max(time.perf_counter()-began,self.graph_cost*.9)

    def tick(self,context):
        global _status
        from . import game_view, game_view_play
        info=self.session.info()
        if info.state in {'exited','closed','error'}:return False
        if info.state!='connected':_status='Runtime tracking: waiting for TagTest';return True
        if self.window.scene!=self.scene:return True
        view = game_view._live
        owns_view = view is not None and view.session is self.session and view.scene == self.scene
        playing = owns_view and game_view_play.active(view)
        if self.playing and not playing:
            self.next_read = 0
        self.playing = playing
        expected=runtime_objects.binding(self.session)
        if self.binding is not None and self.binding!=expected:
            self.clear();self.binding=None;self.geometry_failed.clear()
        if self.pending_apply is not None or self.future is not None:
            if self.pending_apply is not None:value=self.pending_apply.snapshot
            else:
                if not self.future.done():return True
                future,self.future=self.future,None
                value=future.result()
            began=time.perf_counter()
            finished=self.apply(context,value,budget=WorkBudget(),allow_geometry=not playing)
            if owns_view:
                monitor=view.performance()
                monitor.record('runtime',time.perf_counter()-began)
                work=self.pending_apply
                monitor.deferred['runtime']=(len(value.objects)-work.cursor+len(work.deletions or ())-work.delete_cursor) if work else 0
            if not finished:return True
            _status=f'Runtime: {self.counts[0]} characters, {self.counts[1]} vehicles'
            if value.truncated:_status+='; snapshot limit reached'
            if self.geometry_failed:_status+=f'; {len(self.geometry_failed)} geometry previews unavailable'
            if self.ai_counts[0]:_status+=f'; {self.ai_counts[0]} AI linked'
            if self.ai_counts[1]:_status+=f'; {self.ai_counts[1]} AI unassigned'
            if value.ai_detail:_status+='; '+value.ai_detail
        if time.monotonic()>=self.next_read:
            self.future=runtime_objects.snapshot(self.session)
            self.next_read = time.monotonic() + (.25 if playing else .1)
        return True


def start(context,session):
    global _tracker,_status
    from .game_view import gameplay_preview
    if gameplay_preview(session):
        raise ValueError('TagTest Live View is gameplay-only in this build')
    if _tracker is not None and _tracker.session is session and _tracker.scene==context.scene:return
    stop()
    _tracker=Tracker(context,session);_status='Discovering runtime characters and vehicles…'
    if not bpy.app.timers.is_registered(tick):bpy.app.timers.register(tick,first_interval=.1)


def stop():
    global _tracker,_status
    from . import game_view
    monitor=getattr(game_view._live,'_performance',None)
    if monitor is not None:monitor.deferred['runtime']=0
    if _tracker is not None:_tracker.clear()
    _tracker=None;_status='Runtime tracking stopped'
    if bpy.app.timers.is_registered(tick):bpy.app.timers.unregister(tick)


def tracking_updated(self,context):
    if not self.nwo_game_view_track_runtime:stop()


def tick():
    global _status
    if _tracker is None:return None
    try:
        if _tracker.window not in tuple(bpy.context.window_manager.windows):stop();return None
        with bpy.context.temp_override(window=_tracker.window):
            if not _tracker.tick(bpy.context):stop();return None
    except Exception as exc:
        _status=f'Runtime tracking: {exc}'
        if _tracker is not None:
            _tracker.pending_apply=None
            _tracker.next_read=time.monotonic()+2
    return 1/120 if _tracker is not None and _tracker.pending_apply is not None else .05


@persistent
def before_undo(*args):
    if _tracker is not None:
        _tracker.pending_apply=None
        if _tracker.future is not None:_tracker.future.cancel()
        _tracker.future=None
        _tracker.next_read=0


@persistent
def on_load(*args):stop()


@persistent
def clear_saved(*args):
    # Runtime identities expire with the process/map. A saved .blend may still
    # contain their previews; only authored scenario references survive reload.
    for marker in tuple(bpy.data.objects):
        props=getattr(marker,'nwo',None)
        if props is not None and props.get('runtime_read_only') and props.get('runtime_owner'):
            bpy.data.objects.remove(marker,do_unlink=True)
    for collection in tuple(bpy.data.collections):
        if collection.get('runtime_owner') and not collection.all_objects:
            bpy.data.collections.remove(collection)
    prune_collections(tuple(bpy.data.collections),generated=True)


def draw(layout,context,session):
    from .game_view import gameplay_preview
    if gameplay_preview(session):
        return
    ready = runtime_objects.supported(session) and session.info().state == 'connected'
    if not ready and _tracker is None:
        return
    box=layout.box()
    wm=context.window_manager
    box.prop(wm,'nwo_game_view_runtime_expanded',text='Runtime Objects',emboss=False,
             icon='TRIA_DOWN' if wm.nwo_game_view_runtime_expanded else 'TRIA_RIGHT')
    if not wm.nwo_game_view_runtime_expanded:return
    row=box.row(align=True)
    row.prop(wm,'nwo_game_view_runtime_characters');row.prop(wm,'nwo_game_view_runtime_vehicles')
    box.prop(wm,'nwo_game_view_runtime_geometry')
    row=box.row();row.enabled=ready or _tracker is not None
    row.operator('nwo.game_view_runtime',text='Stop Tracking' if _tracker else 'Track Runtime Objects',
                 icon='PAUSE' if _tracker else 'PLAY')
    marker=context.view_layer.objects.active
    if marker is not None and marker.nwo.get('runtime_ai_actor'):
        kind=marker.nwo.get('runtime_ai_kind','UNASSIGNED')
        box.label(text='AI: '+marker.nwo.get('runtime_ai_label',''))
        if kind=='UNASSIGNED':box.label(text='Authored assignment unresolved',icon='INFO')
        else:box.label(text=kind.title()+' • '+marker.nwo.get('runtime_ai_source',''))


def draw_status(layout):
    if _status:
        layout.label(text=_status)


class NWO_OT_RuntimeObjects(bpy.types.Operator):
    bl_idname='nwo.game_view_runtime'
    bl_label='Track Runtime Objects'
    bl_description='Follow live characters and vehicles with read-only Blender markers'

    @classmethod
    def poll(cls, context):
        from .game_view import gameplay_preview
        from .haloscript import _selected
        try:
            session = _selected(context)
            if gameplay_preview(session):
                return False
            return _tracker is not None or (runtime_objects.supported(session)
                                            and session.info().state == 'connected')
        except (OSError, ValueError):
            return _tracker is not None

    @classmethod
    def description(cls, context, properties):
        return 'Stop tracking runtime objects in Blender' if _tracker is not None else cls.bl_description

    def execute(self,context):
        try:
            if _tracker is not None:stop()
            else:
                from .haloscript import _selected
                start(context,_selected(context))
            return {'FINISHED'}
        except Exception as exc:self.report({'ERROR'},str(exc));return {'CANCELLED'}


def register():
    for name,label,default in (
        ('track_runtime','Track Runtime Objects',False),('runtime_characters','AI / Characters',True),
        ('runtime_vehicles','Vehicles',True),('runtime_geometry','Import Runtime Geometry',False),
        ('runtime_expanded','Runtime Objects',False)):
        kwargs={'update':tracking_updated} if name=='track_runtime' else {}
        setattr(bpy.types.WindowManager,'nwo_game_view_'+name,bpy.props.BoolProperty(name=label,default=default,options={'SKIP_SAVE'},**kwargs))
    bpy.utils.register_class(NWO_OT_RuntimeObjects)
    bpy.app.handlers.load_pre.append(on_load)
    bpy.app.handlers.load_post.append(clear_saved)
    for handlers in (bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):handlers.append(before_undo)
    # Blender restricts bpy.data during add-on registration. Clean up saved
    # previews once registration has finished and scene data is available.
    bpy.app.timers.register(clear_saved)


def unregister():
    if bpy.app.timers.is_registered(clear_saved):bpy.app.timers.unregister(clear_saved)
    stop()
    if bpy.app.timers.is_registered(tick):bpy.app.timers.unregister(tick)
    if on_load in bpy.app.handlers.load_pre:bpy.app.handlers.load_pre.remove(on_load)
    if clear_saved in bpy.app.handlers.load_post:bpy.app.handlers.load_post.remove(clear_saved)
    for handlers in (bpy.app.handlers.undo_pre,bpy.app.handlers.redo_pre):
        if before_undo in handlers:handlers.remove(before_undo)
    bpy.utils.unregister_class(NWO_OT_RuntimeObjects)
    for name in ('track_runtime','runtime_characters','runtime_vehicles','runtime_geometry','runtime_expanded'):
        delattr(bpy.types.WindowManager,'nwo_game_view_'+name)
