"""AI Outliner collections, reference imports and Reach spawn authoring."""
import json
from pathlib import Path, PureWindowsPath

import bpy
from mathutils import Euler,Matrix,Vector

from ... import import_transform, utils
from ...coordinate_system import CoordinateSystem
from ...game.remote_quick import scenario_tag
from ...tags import scenario_ai


def ensure_collections(context,catalog,parent=None,*,group_ids=None,runtime=False):
    """Reuse authored identities; runtime tracking creates only required ancestors."""
    parent=parent or context.scene.collection
    sources={};collections={}
    groups={g.id:g for g in catalog.groups}
    selected=set(groups) if group_ids is None else set(group_ids)&set(groups)
    for identity in tuple(selected):
        visited=set()
        while identity:
            if identity in visited:raise ValueError('AI group parent cycle')
            if identity not in groups:raise ValueError('AI group parent is missing from the scenario catalog')
            visited.add(identity);selected.add(identity)
            identity=groups[identity].parent
    rows=[g for g in catalog.groups if g.id in selected]
    existing_groups={c.get('scenario_ai_id'):c for c in context.scene.collection.children_recursive
                     if c.get('scenario_ai_id') and c.get('scenario_ai_game')==catalog.game}
    new_collections=[]
    try:
        for source in dict.fromkeys([g.source for g in rows]):
            source_id=catalog.game+':'+source.replace('\\','/').casefold()
            root=existing_groups.get(source_id)
            if root is None:
                root=bpy.data.collections.new(f'AI — {PureWindowsPath(source).stem}')
                parent.children.link(root);new_collections.append(root)
                root['scenario_ai_id']=source_id;root['scenario_ai_game']=catalog.game
                if runtime:root['runtime_ai_generated']=True
            if not runtime:root.pop('runtime_ai_generated',None)
            sources[source]=root
        for g in rows:
            collection=existing_groups.get(g.id)
            if collection is None:
                collection=bpy.data.collections.new(f'{g.kind.title()} {g.path[-1][1]+1}: {g.name}')
                new_collections.append(collection)
                if runtime:collection['runtime_ai_generated']=True
            if not runtime:collection.pop('runtime_ai_generated',None)
            collection['scenario_ai_id']=g.id;collection['scenario_ai_game']=catalog.game
            collection['scenario_ai_kind']=g.kind;collection['scenario_ai_source']=g.source
            collection['scenario_ai_parent']=g.parent;collection['scenario_ai_metadata']=json.dumps(g.metadata)
            collections[g.id]=collection
        for g in rows:
            collection=collections[g.id]
            owner=collections.get(g.parent,sources[g.source])
            if collection.name not in owner.children:owner.children.link(collection)
            for previous in (*existing_groups.values(),*sources.values()):
                if previous is not owner and collection.name in previous.children:
                    previous.children.unlink(collection)
        return collections,new_collections,sources
    except Exception:
        for collection in reversed(new_collections):bpy.data.collections.remove(collection)
        raise


def import_catalog(context,catalog,parent=None):
    created=[];new_collections=[]
    try:
        collections,new_collections,sources=ensure_collections(context,catalog,parent)
        existing_points={ob.nwo.get('scenario_ai_id'):ob for ob in context.scene.objects
                         if ob.nwo.get('scenario_ai_id') and ob.nwo.get('scenario_ai_game')==catalog.game}
        for p in catalog.spawns:
            ob=existing_points.get(p.id)
            owner=collections.get(p.group,sources[p.source])
            if ob is None:
                ob=bpy.data.objects.new(p.name,None);created.append(ob)
                ob.empty_display_type='CIRCLE' if p.kind=='FORMATION' else 'ARROWS'
                ob.empty_display_size=import_transform.distance(.5 if p.kind=='FORMATION' else .2)
                ob.matrix_world=spawn_matrix(p, context.scene.nwo)
                set_spawn_baseline(ob, p, catalog.tags_root)
                ob.nwo.export_this=False
            # Refresh native membership without overwriting reference transforms
            # or removing collections the user added themselves.
            if ob.name not in owner.objects:owner.objects.link(ob)
            for previous in tuple(ob.users_collection):
                if previous is not owner and previous.get('scenario_ai_game')==catalog.game and previous.get('scenario_ai_id'):
                    previous.objects.unlink(ob)
            ob.nwo['scenario_ai_id']=p.id;ob.nwo['scenario_ai_game']=catalog.game
            ob.nwo['scenario_ai_kind']=p.kind;ob.nwo['scenario_ai_source']=p.source
            ob.nwo['scenario_ai_group']=p.group;ob.nwo['scenario_ai_native_path']=json.dumps(p.path)
            ob.nwo['scenario_ai_metadata']=json.dumps(p.metadata)
            # Keep local reference-frame coordinates explicitly labelled and
            # hidden until their object/bone frame is resolved. Rendering them
            # as world positions would silently put the spawn in the wrong spot.
            if p.metadata.get('reference frame',-1)>=0:
                ob.nwo['scenario_ai_local_frame']=True
                ob.hide_set(True)
        context.view_layer.update()
        return created
    except Exception:
        for ob in created:bpy.data.objects.remove(ob,do_unlink=True)
        for collection in reversed(new_collections):bpy.data.collections.remove(collection)
        raise


def import_document(context,document,parent=None):
    groups,spawns=scenario_ai.read_document(document)
    catalog = scenario_ai.Catalog(document.game, document.path, tuple(groups), tuple(spawns), str(document.tags_root))
    return import_catalog(context, catalog, parent)


def spawn_matrix(point, scene_nwo):
    yaw, pitch, roll = point.rotation
    world = Matrix.LocRotScale(Vector(point.position) * 100, Euler((roll, -pitch, yaw), 'ZYX'), Vector.Fill(3, 1))
    return import_transform.marker_matrix(world, scene_nwo)


def set_spawn_baseline(ob, point, root):
    if point.revision and root:
        ob.nwo['scenario_ai_tags_root'] = str(root)
        ob.nwo['scenario_ai_revision'] = point.revision
        ob.nwo['scenario_ai_rotation'] = point.rotation


def sample_spawn(ob, context, graph=None):
    graph = graph if graph is not None else context.evaluated_depsgraph_get()
    matrix = ob.evaluated_get(graph).matrix_world
    basis = matrix.to_3x3()
    if basis.determinant() <= 0 or any(abs(col.length - 1) > 1e-4 for col in basis.col):
        raise ValueError('Reach spawn points require unit scale.')
    if any(abs(basis.col[i].dot(basis.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2))):
        raise ValueError('Reach spawn points cannot use sheared transforms.')
    coordinates = CoordinateSystem.from_scene(context.scene.nwo)
    axes = import_transform.rotation_matrix(context.scene.nwo).to_3x3()
    local = axes.transposed() @ basis @ axes
    yaw, pitch, roll = ob.nwo.get('scenario_ai_rotation', (0., 0., 0.))
    euler = local.to_euler('ZYX', Euler((roll, -pitch, yaw), 'ZYX'))
    position = (axes.transposed() @ matrix.translation) * coordinates.to_world_scale
    return tuple(position), (euler.z, -euler.y, euler.x)


def reach_source(source):
    if utils.get_game() != 'reach':
        raise ValueError('AI spawn authoring is available for Reach scenarios.')
    tags_root = Path(utils.get_tags_path()).resolve()
    return tags_root, scenario_tag(tags_root, source)


def spawn_source(ob):
    root, source = reach_source(ob.nwo['scenario_ai_source'])
    original = ob.nwo.get('scenario_ai_tags_root')
    if original and Path(original) != root:
        raise ValueError('Select the project this AI spawn was imported from.')
    return root, source


def authorable(ob):
    return (ob is not None and ob.type == 'EMPTY' and ob.nwo.get('scenario_ai_game') == 'reach'
            and ob.nwo.get('scenario_ai_kind') == 'SPAWN' and not ob.nwo.get('scenario_ai_local_frame')
            and bool(ob.nwo.get('scenario_ai_id') or ob.nwo.get('scenario_ai_template')))


def spawn_edit(ob, context, graph=None):
    props = ob.nwo
    template = props.get('scenario_ai_template')
    position, rotation = sample_spawn(ob, context, graph)
    return scenario_ai.SpawnEdit(template or props['scenario_ai_id'], props.get('scenario_ai_revision'),
                                 position, rotation, ob.nwo_ai_spawn_name if template else None)


def bind_saved_spawn(ob, point, root):
    props = ob.nwo
    props['scenario_ai_id'] = point.id
    props['scenario_ai_native_path'] = json.dumps(point.path)
    props['scenario_ai_metadata'] = json.dumps(point.metadata)
    if props.get('scenario_ai_template'):
        ob.name = point.name
        del props['scenario_ai_template']
    set_spawn_baseline(ob, point, root)


class NWO_OT_ImportAISpawns(bpy.types.Operator):
    bl_idname = 'nwo.import_ai_spawns'
    bl_label = 'Import AI Spawns'
    bl_description = 'Import authored AI points and squad collections from the selected Reach scenario'
    bl_options = {'UNDO'}
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        try:
            root, source = reach_source(self.scenario)
            catalog = scenario_ai.read(root, source, 'reach')
            created = import_catalog(context, catalog)
            from . import ai_authoring
            ai_authoring.begin(context, (root / source).resolve(), root, catalog)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, f'Imported {len(created)} AI markers')
        return {'FINISHED'}


class NWO_OT_ApplyAISpawn(bpy.types.Operator):
    bl_idname = 'nwo.apply_ai_spawn'
    bl_label = 'Apply Spawn'
    bl_description = 'Save the selected Reach spawn point to its scenario tag'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return authorable(context.object)

    def execute(self, context):
        ob = context.object
        from . import ai_authoring
        if ob.nwo.get(ai_authoring.KEY):
            return bpy.ops.nwo.save_scenario_tag(scenario=context.scene.nwo_ai_authoring.source)
        props = ob.nwo
        template = props.get('scenario_ai_template')
        try:
            root, source = spawn_source(ob)
            spawn_id = template or props['scenario_ai_id']
            if not template and any(other != ob and other.nwo.get('scenario_ai_id') == spawn_id
                                    and other.nwo.get('scenario_ai_game') == 'reach' for other in context.scene.objects):
                raise ValueError('Multiple markers refer to this spawn. Use Duplicate Spawn at Cursor for a new spawn.')
            from ...tags.scenario_edits import save
            [(point, changed)] = save(source, root, spawns=(spawn_edit(ob, context),)).spawns
            bind_saved_spawn(ob, point, root)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, 'Saved spawn. Reload TagTest to preview.' if changed else 'Spawn is up to date')
        return {'FINISHED'}


class NWO_OT_ReloadAISpawn(bpy.types.Operator):
    bl_idname = 'nwo.reload_ai_spawn'
    bl_label = 'Reload Spawn'
    bl_description = 'Replace the selected marker transform with the value in the scenario tag'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return authorable(context.object) and bool(context.object.nwo.get('scenario_ai_id'))

    def execute(self, context):
        ob = context.object
        try:
            root, source = spawn_source(ob)
            catalog = scenario_ai.read(root, source, 'reach')
            point = scenario_ai.world_spawn(catalog.spawns, ob.nwo['scenario_ai_id'])
            if point.group != ob.nwo.get('scenario_ai_group'):
                raise ValueError('The spawn changed squads or cells. Remove its marker and import again.')
            ob.matrix_world = spawn_matrix(point, context.scene.nwo)
            ob.nwo['scenario_ai_metadata'] = json.dumps(point.metadata)
            set_spawn_baseline(ob, point, root)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DuplicateAISpawn(bpy.types.Operator):
    bl_idname = 'nwo.duplicate_ai_spawn'
    bl_label = 'Duplicate Spawn at Cursor'
    bl_description = 'Create an unsaved spawn using the selected spawn settings, squad, cell and BSP'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return (authorable(context.object) and bool(context.object.nwo.get('scenario_ai_id'))
                and bool(context.object.nwo.get('scenario_ai_revision')))

    def execute(self, context):
        source = context.object
        from . import ai_authoring
        if source.nwo.get(ai_authoring.KEY):
            return bpy.ops.nwo.ai_point_duplicate(name=source.nwo_ai_point.tag_name[:26] + '_copy')
        owner = next((collection for collection in source.users_collection
                      if collection.get('scenario_ai_id') == source.nwo.get('scenario_ai_group')), None)
        if owner is None:
            self.report({'ERROR'}, 'Keep the source spawn in its AI Outliner collection.')
            return {'CANCELLED'}
        ob = bpy.data.objects.new('New AI Spawn', None)
        ob.empty_display_type = 'ARROWS'
        ob.empty_display_size = source.empty_display_size
        matrix = source.matrix_world.copy()
        matrix.translation = context.scene.cursor.location
        ob.matrix_world = matrix
        ob.nwo.export_this = False
        for key in ('game', 'kind', 'source', 'group', 'tags_root', 'revision', 'rotation', 'metadata'):
            ob.nwo[f'scenario_ai_{key}'] = source.nwo[f'scenario_ai_{key}']
        ob.nwo['scenario_ai_template'] = source.nwo['scenario_ai_id']
        ob.nwo_ai_spawn_name = 'new_spawn'
        owner.objects.link(ob)
        context.view_layer.update()
        if ob.name in context.view_layer.objects:
            for selected in context.selected_objects:
                selected.select_set(False)
            ob.select_set(True)
            context.view_layer.objects.active = ob
        return {'FINISHED'}


class NWO_PT_AISpawn(bpy.types.Panel):
    bl_label = 'Halo AI Spawn'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'object'

    @classmethod
    def poll(cls, context):
        ob = context.object
        return ob is not None and bool(ob.nwo.get('scenario_ai_id') or ob.nwo.get('scenario_ai_template'))

    def draw(self, context):
        ob = context.object
        from . import ai_authoring
        if ai_authoring.draw_point(self.layout, ob):
            return
        draw_details(self.layout, context, ob)
        restriction = json.loads(ob.nwo.get('scenario_ai_metadata', '{}')).get('authoring_issue')
        if restriction:
            self.layout.label(text=restriction, icon='LOCKED')
            return
        if not authorable(ob):
            self.layout.label(text='Reference marker', icon='LOCKED')
            return
        if ob.nwo.get('scenario_ai_template'):
            self.layout.prop(ob, 'nwo_ai_spawn_name', text='Spawn Name')
        else:
            self.layout.operator('nwo.reload_ai_spawn', icon='FILE_REFRESH')
            self.layout.operator('nwo.duplicate_ai_spawn', icon='DUPLICATE')
        root = ob.nwo.get('scenario_ai_tags_root')
        if root:
            self.layout.operator('nwo.save_scenario_tag', icon='FILE_TICK').scenario = str(
                Path(root) / ob.nwo['scenario_ai_source'])


def draw_reference(layout,context):
    ob=context.view_layer.objects.active
    props=getattr(ob,'nwo',None) if ob is not None else None
    if props is None or not hasattr(props,'get') or not props.get('scenario_ai_id'):return
    if authorable(ob):
        return
    box=layout.box();box.label(text='AI Spawn Reference')
    draw_details(box, context, ob)


def draw_details(box, context, ob):
    box.label(text=ob.nwo.get('scenario_ai_kind','').replace('_',' ').title())
    box.label(text=ob.nwo.get('scenario_ai_source',''))
    owner=next((c for c in ob.users_collection if c.get('scenario_ai_id')==ob.nwo.get('scenario_ai_group')),None)
    groups={c.get('scenario_ai_id'):c for c in context.scene.collection.children_recursive if c.get('scenario_ai_id')}
    chain=[]
    seen=set()
    while owner is not None and owner.name not in seen:
        seen.add(owner.name)
        chain.append(owner.name);owner=groups.get(owner.get('scenario_ai_parent',''))
    for name in reversed(chain):box.label(text=name)
    metadata=json.loads(ob.nwo.get('scenario_ai_metadata','{}'))
    issues=[metadata.get('assignment_issue')]
    issues.extend(json.loads(c.get('scenario_ai_metadata','{}')).get('assignment_issue')
                  for c in groups.values() if c.name in seen)
    for issue in filter(None,issues):box.label(text=issue,icon='ERROR')
    if metadata.get('formation'):box.label(text='Formation: '+str(metadata['formation']))
    if metadata.get('structure bsp', -1) >= 0:box.label(text=f"BSP {metadata['structure bsp']}")
    if ob.nwo.get('scenario_ai_local_frame'):box.label(text='Object/bone reference frame: local coordinates',icon='INFO')


classes = (NWO_OT_ImportAISpawns, NWO_OT_ApplyAISpawn, NWO_OT_ReloadAISpawn, NWO_OT_DuplicateAISpawn, NWO_PT_AISpawn)


def register():
    from . import ai_authoring
    ai_authoring.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.nwo_ai_spawn_name = bpy.props.StringProperty(name='Spawn Name')


def unregister():
    del bpy.types.Object.nwo_ai_spawn_name
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    from . import ai_authoring
    ai_authoring.unregister()
