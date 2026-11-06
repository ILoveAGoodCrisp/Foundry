"""AI spawn reference imports. Native group IDs remain independent of Blender names."""
import json
from pathlib import PureWindowsPath

import bpy
from mathutils import Euler,Matrix,Vector

from ... import import_transform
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
                yaw,pitch,roll=p.rotation
                world=Matrix.LocRotScale(Vector(p.position)*100,Euler((roll,-pitch,yaw),'ZYX'),Vector.Fill(3,1))
                ob.matrix_world=import_transform.marker_matrix(world)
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
    return import_catalog(context,scenario_ai.Catalog(document.game,document.path,tuple(groups),tuple(spawns)),parent)


def draw_reference(layout,context):
    ob=context.view_layer.objects.active
    props=getattr(ob,'nwo',None) if ob is not None else None
    if props is None or not hasattr(props,'get') or not props.get('scenario_ai_id'):return
    box=layout.box();box.label(text='AI Spawn Reference')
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
    if ob.nwo.get('scenario_ai_local_frame'):box.label(text='Object/bone reference frame: local coordinates',icon='INFO')
    box.label(text='Reference import; AI tag export is not enabled',icon='INFO')
