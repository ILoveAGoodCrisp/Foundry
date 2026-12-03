"""Dirty-row sampling for Sapien AI authoring; no per-frame scene snapshots."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import time

from ..game import sapien_ai
from ..game.object_transform import key as tag_key
from ..game.sapien_ai_palettes import references
from ..game.sapien_ai_tree import canonical, shape
from ..game.sapien_palettes import AI_CATEGORIES
from ..tags import scenario_ai_edits as edits


def changed(owner, context):
    from . import game_view
    view=game_view._live
    controller=getattr(view,'sapien_sync',None)
    if controller is not None and context.scene==view.scene:
        controller.ai.note(owner)


def restored(context):
    from . import game_view
    view=game_view._live
    controller=getattr(view,'sapien_sync',None)
    if controller is not None and context.scene==view.scene:controller.ai.restore()


class Sampler:
    def __init__(self, controller):
        self.controller=controller
        self.signature=None
        self.registry={};self.definitions={};self.identities={};self.identity_keys={};self.samples={}
        self.dirty=set();self.errors={};self.transforms=set()
        self.rejected={}
        self.next_scan=0.;self.replace=None;self.last_error=''
        self.replace_keys=set()
        self.catalog=None
        self.structure_pending=False
        self.baseline_sent=None
        self.palette_pending=False
        self.palette_targets=set()
        self.palette_rows={}
        self.palette_sent=self.palette_blocked=False
        self.formations = {}
        self.preview_at = 0.
        self.preview_token = self.preview_transform = None
        self.frame_request = 0
        self.frame_notice = None

    def preview_request(self, context, now):
        from .scenario import formation_preview, workspaces
        if now < self.preview_at:
            return None
        self.preview_at = now + .25
        scene = context.scene
        if ('ai' not in self.controller.state or workspaces.mode(context.workspace) != 'PLACEMENTS'
                or not scene.nwo_show_formation_pattern
                or Path(scene.nwo_ai_authoring.source) != self.controller.root / self.controller.source):
            self.preview_token = self.preview_transform = None
            return None
        ob = formation_preview.selected_spawn(context)
        pose = formation_preview.local_spawn(scene, ob)
        if pose is None:
            self.preview_token = self.preview_transform = None
            return None
        token = (scene.session_uid, ob.session_uid, pose.index, pose.binding.frame)
        if token != self.preview_token:
            self.preview_transform = None
        self.preview_token = token
        return token

    def inspect_preview(self, token, deadline):
        from ..game.sapien_ai import live_spawn_frame
        from ..game.sapien_reference_frames import read_table, sample
        writer = self.controller.state['ai']
        index, frame = token[-2:]
        try:
            table, _, _ = read_table(writer)
            live_spawn_frame(table, (index, -1, frame.pack().hex()))
            return token, sample(writer.session, writer.expected, [frame], deadline).get(frame)
        except (OSError, RuntimeError, ValueError):
            pass
        return token, None

    def consume_preview(self, context, result):
        token, transform = result
        if token == self.preview_token and transform != self.preview_transform:
            self.preview_transform = transform
            if context.area:
                context.area.tag_redraw()

    def note(self, owner):
        from .scenario.ai_authoring import KEY
        key=owner.nwo.get(KEY) if hasattr(owner,'nwo_ai_point') else owner.get(KEY)
        if key:self.mark(key)

    def mark(self, key):
        self.dirty.add(key)
        if self.palette_blocked and key in self.palette_targets:
            self.retry_palette()
        if self.last_error: self.structure_pending=True
        # An invalid row rejects its whole small transaction. Retry its other
        # rows when the user next edits, rather than losing those edits or
        # repeatedly resubmitting an unchanged invalid draft every frame.
        self.dirty.update(self.identity_keys[i] for i in self.rejected if i in self.identity_keys)

    def restore(self):
        self.frame_request += 1
        self.frame_notice = None
        self.preview_at = 0.
        self.preview_token = self.preview_transform = None
        self.signature=None;self.next_scan=0.;self.samples.clear()
        self.dirty={'refresh'}  # Pending even before the next viewport tick.
        self.errors.clear();self.replace=None;self.last_error=''
        self.rejected.clear()
        self.palette_sent=self.palette_blocked=False

    def acknowledged(self, identities, error, action_error=''):
        if self.palette_sent:
            self.palette_blocked=bool(error)
            self.palette_sent=False
        for identity in identities:
            if error:
                self.rejected[identity]=error
                self.samples.pop(self.identity_keys.get(identity),None)
            else:self.rejected.pop(identity,None)
        self.last_error=next(iter(self.rejected.values()),error or action_error)
        if error or action_error:self.replace=None

    def dependencies_changed(self):
        if not self.last_error:
            return
        # Retry a rejected draft once its objective/navigation dependency has
        # been acknowledged. Never replay a place/erase action or poll errors.
        self.structure_pending = True
        self.dirty.update(self.identity_keys[i] for i in self.rejected if i in self.identity_keys)
        if self.palette_blocked:
            self.retry_palette()

    def retry_palette(self):
        self.palette_pending=True
        self.palette_blocked=False
        self.palette_rows.clear()
        self.dirty.update(self.palette_targets)

    def refresh(self, context):
        from .scenario import ai_authoring as ui
        c=self.controller;draft=context.scene.nwo_ai_authoring
        signature=(draft.source,draft.root,draft.baseline,draft.data)
        if ('loadout_source' in self.errors or 'formation_source' in self.errors) and time.monotonic() >= self.next_scan:
            self.signature = None
            self.last_error = ''
        if signature!=self.signature:
            self.signature=signature;self.registry.clear();self.definitions.clear();self.identities.clear()
            self.dirty.clear();self.errors.clear();self.next_scan=0.
            self.catalog=None
            self.formations.clear()
            self.baseline_sent=None
            self.palette_targets.clear()
            self.palette_rows.clear()
            self.palette_blocked=False
            if not draft.data or Path(draft.source).resolve()!=(c.root/c.source).resolve() or Path(draft.root).resolve()!=c.root.resolve():
                return
            state=deepcopy(ui.data(context))
            if any('formations' not in squad for squad in state['squads']):
                self.last_error = 'Restore the matching scenario tag to sync its squad formations.'
                self.errors['formation_source'] = self.last_error
                self.next_scan = time.monotonic() + 1.
                return
            if any(edits.EQUIPMENT not in cell['choices'] or any('conditions' not in choice for choices in cell['choices'].values() for choice in choices)
                   for squad in state['squads'] for cell in squad['cells']):
                self.last_error = 'Restore the matching scenario tag to sync its cell loadouts.'
                self.errors['loadout_source'] = self.last_error
                self.next_scan = time.monotonic() + 1.
                return
            present={ob.nwo[ui.KEY] for ob in context.scene.objects if ob.nwo.get(ui.KEY) and ui.belongs_to_draft(ob.nwo,draft)}
            self.point_presence=present
            for squad in state['squads']:
                squad['points']=[p for p in squad['points'] if p['key'] in present]
                self.formations.update((row['key'], (squad, row)) for row in squad['formations'])
            current=canonical(state)
            entries=list(sapien_ai.rows(current))
            counts=Counter(k for _,k,_ in entries)
            if any(n>1 for n in counts.values()):
                self.errors['structure']='Duplicate AI draft identities';return
            self.definitions={k:deepcopy(row) for _,k,row in entries}
            self.identities={k:identity for identity,k,_ in entries}
            self.identity_keys={identity:k for identity,k,_ in entries}
            self.group_indices={g['key']:g['native'] for g in current['groups']}
            self.cell_indices={s['native']:{c['key']:c['native'] for c in s['cells']} for s in current['squads']}
            self.catalog=dict(topology=sapien_ai.topology(current),palettes=state['palettes'],zones=state['zones'],objectives=state['objectives'],
                              baseline=ui.data(context, 'baseline'))
            self.catalog['pose_frames'] = {self.identities[row['key']]: row['pose_frame']
                for squad in state['squads'] for family in ('points', 'formations') for row in squad[family]
                if 'pose_frame' in row}
            manager = getattr(c.state.get('ai'), 'palette_loader', None)
            if manager is not None:
                pending = {kind: {i for i, path in enumerate(paths)
                                  if path and tag_key(path) not in manager.paths[AI_CATEGORIES[kind]]}
                           for kind, paths in state['palettes'].items()}
                if any(pending.values()):
                    self.palette_targets = {key for identity, key, values in entries
                                            if any(index in pending[palette] for palette, index in references(identity[0], values))}
            self.palette_pending=True
            self.structure_pending=True
            self.dirty.update(self.definitions)
        if self.catalog is None: return
        now=time.monotonic()
        if now>=self.next_scan:
            self.next_scan=now+1.
            owners=[(owner[ui.KEY],owner) for owner in context.scene.collection.children_recursive
                    if owner.get(ui.KEY) and ui.belongs_to_draft(owner,draft)]
            owners.extend((ob.nwo[ui.KEY],ob) for ob in context.scene.objects if ob.nwo.get(ui.KEY) and ui.belongs_to_draft(ob.nwo,draft))
            present={k for k,owner in owners if hasattr(owner,'nwo_ai_point')}
            if present!=self.point_presence:
                self.signature=None
                self.refresh(context)
                return
            # Previously imported formation markers may have only a native
            # source path. Preserve logical formation rows even without a marker.
            missing = self.formations.keys() - present
            if missing:
                from .scenario import spawn_formations
                try:
                    lookup = spawn_formations.markers(context)
                    for key in missing:
                        squad, row = self.formations[key]
                        marker = spawn_formations.marker_for(context, squad, row, lookup)
                        if marker is not None:
                            owners.append((key, marker))
                except ValueError as exc:
                    self.errors['formation_markers'] = str(exc)
                    return
            self.errors.pop('formation_markers', None)
            counts=Counter(k for k,_ in owners)
            self.registry={k:owner for k,owner in owners if k in self.definitions and counts[k]==1}
            self.uid_keys={owner.session_uid:k for k,owner in self.registry.items() if hasattr(owner,'nwo_ai_point')}
            for k in self.definitions:
                if k not in self.registry:
                    if counts[k] == 0 and k in self.formations:
                        self.errors.pop(k, None)
                    elif counts[k]==0 and self.identities[k][0]=='point':
                        self.structure_pending=True  # Ordinary Blender Delete is authored too.
                        self.errors.pop(k,None)
                    else:self.errors[k]='Missing or duplicate AI collection/marker; use the AI authoring controls'
                elif self.errors.get(k,'').startswith('Missing or duplicate'):
                    self.errors.pop(k);self.dirty.add(k)
        for uid in self.transforms:
            k=getattr(self,'uid_keys',{}).get(uid)
            if k:self.mark(k)
        self.transforms.clear()

    def sample(self, context, key, graph):
        from .scenario import ai, ai_authoring as ui
        if key in self.formations:
            from .scenario import spawn_formations
            _, row = self.formations[key]
            marker = self.registry.get(key)
            if marker is not None:
                row = spawn_formations.sample_row(context, marker, deepcopy(row), graph)
            return sapien_ai.formation_values(row)
        owner=self.registry[key];identity=self.identities[key];kind=identity[0]
        value=deepcopy(self.definitions[key])
        p=owner.nwo_ai_point if kind=='point' else owner.nwo_ai_group
        value['name']=p.tag_name
        if kind in {'group','squad'}:
            parent=p.parent
            if parent not in {'NONE',''} and parent not in self.group_indices: raise ValueError('Choose a loaded squad group')
            value['parent']=self.group_indices.get(parent,-1)
            value['objective' if kind=='group' else 'initial objective']=int(p.objective or '-1')
        if kind=='squad':
            value.update(team=int(p.team or '0'), **{'initial zone':int(p.zone or '-1'),'initial task':int(p.task or '-1')})
        elif kind=='cell':
            value.update({'normal diff count':p.count,'vehicle type':int(p.vehicle or '-1'),
                          'vehicle variant':p.vehicle_variant,'Placement script':p.script})
            for name in ui.CHOICE_PROPS:
                value['choices'][name] = ui.sampled_choices(p, name, value['choices'][name])
        elif kind=='point':
            if owner.nwo.get('scenario_ai_local_frame'):
                if ui.spawn_for_object(owner, ui.data(context), context.scene.nwo_ai_authoring) is None:
                    return deepcopy(self.definitions[key])
            else:
                position,rotation=ai.sample_spawn(owner,context,graph)
                if not edits.equal(position,value['position']):value['position']=list(position)
                if not edits.rotation_equal(rotation,value['rotation']):value['rotation']=list(rotation)
            cells=self.cell_indices[identity[1]]
            if p.cell not in {'NONE',''} and p.cell not in cells: raise ValueError('Choose a loaded cell')
            value['cell']=cells.get(p.cell,-1)
            value['placement script']=p.script
            for field,prop in (('character type','character'),('initial weapon','weapon'),('initial secondary weapon','secondary'),('initial equipment','equipment'),('vehicle type','vehicle')):
                value[field]=int(getattr(p,prop) or '-1')
        return value

    def tick(self, context):
        from .scenario import ai_authoring as ui
        self.refresh(context)
        if self.catalog is None or self.palette_blocked or 'formation_markers' in self.errors:return {},None,None
        if self.structure_pending:
            self.structure_pending=False
            model=self.controller.state.get('ai')
            if model is not None:
                desired=ui.snapshot(context)
                if shape(desired)!=shape(model.model):
                    if self.errors:return {},None,None
                    catalog=dict(self.catalog,structure=desired)
                    # The structure snapshot includes every pending RNA edit.
                    self.dirty.clear();self.samples.clear()
                    self.palette_sent=bool(self.palette_targets)
                    self.palette_rows.clear()
                    self.palette_pending=False
                    return {},catalog,None
        updates={};graph=None;began=time.perf_counter();count=0
        with_palette = self.palette_pending and bool(self.palette_targets)
        eligible = self.dirty & self.palette_targets if with_palette else self.dirty
        while eligible and count<4 and time.perf_counter()-began<.002:
            priority=eligible & self.replace_keys
            k=next(iter(priority)) if priority else next(iter(eligible))
            self.dirty.remove(k);count+=1
            if with_palette:
                eligible.remove(k)
            if k not in self.registry and (k not in self.formations or k in self.errors):continue
            try:
                if self.identities[k][0] in {'point','formation'} and k in self.registry and graph is None:graph=context.evaluated_depsgraph_get()
                value=self.sample(context,k,graph)
                self.errors.pop(k,None)
                if with_palette:
                    self.palette_rows[k]=value
                elif value!=self.samples.get(k):
                    updates[self.identities[k]]=value
                    self.samples[k]=value
            except (ValueError,ReferenceError) as exc:self.errors[k]=str(exc)
        if with_palette:
            if (self.dirty & self.palette_targets or self.palette_rows.keys() != self.palette_targets
                    or self.errors.keys() & self.palette_targets):
                return {},None,None
            updates={self.identities[key]: value for key, value in self.palette_rows.items()}
            self.samples.update(self.palette_rows)
            self.palette_rows.clear()
            self.palette_sent=True
        replace=None
        if not self.dirty.intersection(self.replace_keys) and self.replace is not None:
            if self.errors:
                self.last_error=next(iter(self.errors.values()));self.replace=None
            else:replace,self.replace=self.replace,None
        baseline_changed=(self.signature[2]!=getattr(self.controller.state.get('ai'),'baseline_token',None)
                          and self.signature[2]!=self.baseline_sent)
        if not updates and replace is None and not baseline_changed and not self.palette_pending:return {},None,None
        catalog=dict(self.catalog)
        self.palette_pending=False
        self.baseline_sent=self.signature[2]
        catalog['objectives']=ui.objective_names(context,ui.data(context))
        catalog['zones']=ui.zone_names(context,ui.data(context))
        return updates,catalog,replace

    def request_replace(self, context, squad_key):
        self.refresh(context)
        identity=self.identities.get(squad_key)
        if identity is None or identity[0]!='squad':raise ValueError('Select a loaded squad, cell or starting point')
        if self.errors:raise ValueError(next(iter(self.errors.values())))
        # Prioritize this squad and its ancestors. Ordinary property edits
        # still sample only their own rows. Undo cancels queued re-place.
        self.replace_keys={k for k,i in self.identities.items() if i[0]=='group' or i[1]==identity[1]}
        self.dirty.update(self.replace_keys)
        for k in self.replace_keys:self.samples.pop(k,None)
        if self.last_error:self.structure_pending=True
        self.last_error=''
        self.frame_request += 1
        self.frame_notice = None
        self.replace=dict(key=squad_key,mode='REPLACE')

    def request_action(self, context, target_key, mode):
        self.refresh(context)
        identity=self.identities.get(target_key)
        if identity is None or identity[0] not in {'squad','group','point','formation'}:
            raise ValueError('Select a squad, squad group, starting point or formation')
        if self.errors:raise ValueError(next(iter(self.errors.values())))
        # Flush only this squad/group and its selectors. A group includes its
        # descendants, not every unrelated spawn in the scenario.
        squads={identity[1]} if identity[0]!='group' else set()
        if identity[0]=='group':
            for k,i in self.identities.items():
                if i[0]!='squad':continue
                owner=self.registry.get(k)
                parent=owner.nwo_ai_group.parent if owner else ''
                seen=set()
                while parent not in {'','NONE'} and parent not in seen:
                    if parent==target_key:squads.add(i[1]);break
                    seen.add(parent);group=self.registry.get(parent)
                    parent=group.nwo_ai_group.parent if group else ''
        self.replace_keys={k for k,i in self.identities.items() if i[0]=='group' or i[1] in squads}
        self.dirty.update(self.replace_keys)
        for k in self.replace_keys:self.samples.pop(k,None)
        if self.last_error:self.structure_pending=True
        self.last_error=''
        self.frame_request += 1
        self.frame_notice = None
        self.replace=dict(key=target_key,mode=mode)
        if mode == 'FRAME':
            self.replace['view'] = self.frame_context(context)
            self.replace['request'] = self.frame_request

    def frame_context(self, context):
        from .scenario import ai_authoring as ui
        view = self.controller.view
        if (context.scene != view.scene or context.mode != 'OBJECT' or not context.window
                or not ui.can_frame_spawn(context)):
            return None
        owner = ui.active(context)
        inspected = owner.nwo_ai_group.inspected_spawn if owner else None
        return (context.window.as_pointer(), context.screen.session_uid, context.view_layer.as_pointer(),
                owner.session_uid if owner else None, inspected.session_uid if inspected else None,
                context.active_object.session_uid if context.active_object else None)

    def frame_actors(self, context, request, answer):
        from ..coordinate_system import CoordinateSystem
        from .scenario import objectives
        if (request['request'] != self.frame_request or request['view'] is None
                or request['view'] != self.frame_context(context)):
            return
        name, total, positions = answer
        if positions:
            coordinates = CoordinateSystem.from_scene(context.scene.nwo)
            points = [coordinates.position(p, world_units=True) for p in positions]
            if not objectives.frame_points(context.screen, points, coordinates.distance(2., world_units=True)):
                return
            notice = f'{name} · framed {len(points)} of {total} actors'
        else:
            notice = (f'{name} has no living actors' if total == 0 else
                      f'{name} · actor positions are unavailable')
        self.frame_notice = request['key'], notice
        self.controller.status = notice
