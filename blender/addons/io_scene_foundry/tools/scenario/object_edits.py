"""Scene baselines for explicit object saves, independent of asset export flags."""
from collections import defaultdict
import json
from pathlib import Path
from types import SimpleNamespace

import bpy

from ... import utils
from ...scenario_object_identity import ObjectIdentifier
from ...tags import scenario_object_edits as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import objects

LEDGER = 'foundry_scenario_object_edits'
NEW = 'foundry_new_scenario_object'


def new_identity(context, ob, source):
    from uuid import uuid4
    from ...scenario_object_identity import ObjectIdentifier
    from ...tags.scenario_objects import native_object_type
    from . import node_poses

    if not ob.nwo.get(node_poses.POSE) and (saved_pose := ob.nwo.get(node_poses.SAVED_POSE)):
        ob.nwo[node_poses.POSE] = saved_pose
    used = {o.nwo.scenario_object_identifier for o in markers(context.scene)}
    while True:
        identity = ObjectIdentifier(uuid4().int & 0x7fffffff, -1, native_object_type('reach', ob.nwo.scenario_object_type), 1)
        if identity.encode() not in used: break
    ob.nwo.scenario_object_identifier = identity.encode()
    ob.nwo.scenario_object_source_scenario = source
    ob[NEW] = True
    return identity


def markers(scene, root=None, *, candidates=None):
    from .object_collections import foreign_objects
    foreign = foreign_objects(scene, root) if root is not None else ()
    return [ob for ob in (scene.objects if candidates is None else candidates) if ob not in foreign
            and ob.type == 'EMPTY' and ob.nwo.marker_type == objects.SCENARIO_OBJECT
            and not ob.nwo.get('runtime_read_only')]


def find_placement(scene, path, root, encoded, *, allow_unloaded=False):
    identifier = ObjectIdentifier.decode(encoded)
    matches = []
    for ob in markers(scene, root):
        source = ob.nwo.scenario_object_source_scenario
        if not source or root / source != path:
            continue
        try:
            candidate = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        except ValueError:
            continue
        if candidate is not None and candidate.key == identifier.key:
            matches.append(ob)
    if not matches:
        if allow_unloaded:
            ledger = json.loads(scene.get(LEDGER, '{}'))
            baseline = ledger.get(str(path).casefold(), {}).get('baseline', ())
            if not any(saved and saved.key == identifier.key for saved in map(ObjectIdentifier.decode, baseline)):
                return None
        raise ValueError('The source placement is missing from this scene. It may have been deleted in Blender.')
    if len(matches) != 1:
        raise ValueError('More than one Blender object has this placement ID. Resolve the duplicate before selecting its source.')
    return matches[0]


def placement_tags(scene, scenario, root, *, candidates=None, block=None):
    """Authored palette members in this project and scenario, including newly placed objects."""
    scenario, root = Path(scenario), Path(root)
    members = {}
    for ob in markers(scene, root, candidates=candidates):
        n = ob.nwo
        if block is not None and n.scenario_object_type != block:
            continue
        source = n.scenario_object_source_scenario
        if (source and root / source != scenario) or (not source and n.scenario_child_scenario):
            continue
        path = Path(n.marker_game_instance_tag_name)
        if path.is_absolute():
            if not path.is_relative_to(root):
                continue
            path = path.relative_to(root)
        if path.suffix and '..' not in path.parts:
            members[ob] = n.scenario_object_type, path.as_posix().casefold()
    return members


def placed_loadout_tags(scene, source, root, kind):
    block = {'weapon': 'weapons', 'equipment': 'equipment', 'vehicle': 'vehicles'}.get(kind)
    if block is None:
        return set()
    return {path for _, path in placement_tags(scene, source, root, block=block).values() if path.endswith('.' + kind)}


def check_baseline_project(scene, target, root, state, local_rows):
    """An older .blend could have recorded an ID owned only by a different kit."""
    if state.get('project_scoped'):
        return
    missing = set(state['baseline']).difference(ob.nwo.scenario_object_identifier for ob in local_rows)
    if missing:
        from .object_collections import foreign_objects
        for ob in foreign_objects(scene, root):
            if (ob.type == 'EMPTY' and ob.nwo.marker_type == objects.SCENARIO_OBJECT
                    and ob.nwo.scenario_object_identifier in missing
                    and (root / ob.nwo.scenario_object_source_scenario) == target):
                raise ValueError(f'Reload Scenario Objects for {target.name}. The older Blender placement list includes an ID from another project.')
    state['project_scoped'] = True


def sources(path, root):
    result = []
    def visit(source):
        source = (root / source).resolve()
        if not source.is_relative_to(root):
            raise ValueError('Scenario references must stay in the current project tags folder.')
        if source in result:
            return
        result.append(source)
        with ScenarioDocument(source, tags_root=root, game='reach', must_exist=True) as doc:
            field = doc.tag.root().field('child scenarios')
            for row in field.as_block() if field is not None else ():
                ref = doc.reference(row, 'tag')
                if ref is not None:
                    visit(ref.RelativePathWithExtension)
    with read_only_tags():
        visit(path)
    return result


def begin(context, path, root):
    from . import workspaces
    root = Path(root).resolve()
    path = (root / path).resolve()
    ledger = json.loads(context.scene.get(LEDGER, '{}'))
    family = sources(path, root)
    workspaces.note_family(path, family)
    for target in family:
        relative = target.relative_to(root).as_posix()
        key = str(target).casefold()
        if key in ledger:
            continue
        with read_only_tags(), ScenarioDocument(target, tags_root=root, game='reach', must_exist=True) as doc:
            from ...tags.scenario_resource_layout import object_layout
            known = {point.identifier.encode() for point, _, _ in tags.read_placements(doc) if point.identifier}
            imported = [ob.nwo.scenario_object_identifier for ob in markers(context.scene, root)
                        if ob.nwo.scenario_object_source_scenario.replace('\\', '/').casefold() == relative.casefold()
                        and ob.nwo.scenario_object_identifier in known]
            ledger[key] = dict(revision=tags.revision(doc), baseline=imported, layout=object_layout(doc), project_scoped=True)
    context.scene[LEDGER] = json.dumps(ledger)
    from . import devices, performances
    devices.begin(context, path, root)
    performances.placements_changed(context.scene, path, root)


def accept_refresh(scene, path, root, baselines, groups):
    ledger = json.loads(scene.get(LEDGER, '{}'))
    ledger.update(baselines)
    scene[LEDGER] = json.dumps(ledger)
    from . import devices, performances
    performances.placements_changed(scene, path, root)
    draft = scene.nwo_device_groups
    same_source = devices.matching(scene, path) is not None
    clean = not draft.source or devices.tags.encode(devices.rows(draft)) == draft.baseline
    if same_source and clean and draft.revision == groups[1]:
        return
    if same_source or clean:
        active = (draft.groups[draft.active].name.casefold()
                  if same_source and 0 <= draft.active < len(draft.groups) else '')
        devices.load_snapshot(draft, path, root, *groups)
        if active:
            draft.active = next((i for i, row in enumerate(draft.groups) if row.name.casefold() == active), draft.active)


def capture_references(scene):
    from . import devices

    ledger = scene.get(LEDGER)
    draft = scene.nwo_device_groups
    source, root, revision = draft.source, draft.root, draft.revision
    rows, baseline, active = devices.rows(draft), draft.baseline, draft.active

    def restore():
        if ledger is None:
            scene.pop(LEDGER, None)
        else:
            scene[LEDGER] = ledger
        devices.load_snapshot(draft, source, root, rows, revision)
        draft.baseline, draft.active = baseline, active

    return restore


def refresh_matches(old, points):
    """Match each saved row to an unambiguous local placement."""
    from ...tags.scenario_object_resource_merge import match_slots
    from .object_collections import source_key

    previous, desired = defaultdict(lambda: defaultdict(list)), defaultdict(lambda: defaultdict(list))
    originals = tuple(old)
    for i, ob in enumerate(originals):
        try:
            identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        except ValueError:
            continue
        if isinstance(identity, ObjectIdentifier):
            previous[source_key(ob.nwo.scenario_object_source_scenario)][identity].append(i)
    for i, point in enumerate(points):
        if point.identifier is not None:
            desired[source_key(point.source_scenario)][point.identifier].append(i)

    matches = {}
    for source, next_rows in desired.items():
        old_rows = previous[source]
        # A moved editor placement may have a different origin BSP. Only
        # reuse that identity when both the exact and fallback owners are clear.
        ambiguous = {identity.key for rows in (old_rows, next_rows)
                     for identity, copies in rows.items() if len(copies) != 1}
        existing = {identity: copies[0] for identity, copies in old_rows.items()
                    if len(copies) == 1 and (identity.key not in ambiguous or len(next_rows.get(identity, ())) == 1)}
        saved = {identity: copies[0] for identity, copies in next_rows.items()
                 if len(copies) == 1 and (identity.key not in ambiguous or identity in existing)}
        matches.update((target, originals[original])
                       for original, target in match_slots(existing, saved).items())
    return matches


def refresh_bindings(context, old, incoming, points):
    """Bind a validated staging import and preflight retiring parents."""
    matches = {incoming[i]: ob for i, ob in refresh_matches(old, points).items()}

    local = set(context.scene.objects)
    detached = []
    for parent in old.difference(matches.values()):
        for child in parent.children:
            if child in old:
                continue
            if child not in local or child.library or child.override_library or len(child.users_scene) != 1:
                raise ValueError(f'{parent.name}: make its children local to this scene before removing the placement')
            detached.append((child, child.matrix_world.copy()))
    return matches, detached


def merge_coverage(path, root, blocks, bindings):
    """Allow additions in categories that were imported in full before the merge."""
    rows = next((rows for source, rows in bindings if source == path), ())
    tracked = {ob.nwo.scenario_object_identifier for ob in rows}
    if not tracked:
        return frozenset()
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as doc:
        sampled = defaultdict(set)
        for point, _, _ in tags.read_placements(doc):
            if point.identifier is not None:
                sampled[point.block].add(point.identifier.encode())
    all_tracked = all(ids <= tracked for ids in sampled.values())
    return frozenset(block for block in blocks if (sampled[block] or all_tracked) and sampled[block] <= tracked)


def merged_references(scene_objects, placements, complete):
    """Retain tracked rows, newly added rows in complete categories, and their parents."""
    matches = refresh_matches(scene_objects, [point for point, _, _ in placements])
    named = {slot: i for i, (point, _, slot) in enumerate(placements) if point.unique_name}
    identities = {point.identifier.encode(): i for i, (point, _, _) in enumerate(placements)
                  if point.unique_name and point.identifier}
    selected = set(matches)
    selected.update(i for i, (point, _, _) in enumerate(placements) if point.block in complete)
    pending = list(selected)
    while pending:
        point, parent, _ = placements[pending.pop()]
        for i in (named.get(parent), identities.get(point.map_variant_parent)):
            if i is not None and i not in selected:
                selected.add(i)
                pending.append(i)
    return [row for i, row in enumerate(placements) if i in selected]


class RefreshRollback:
    """Keep the original Blender IDs alive until the blend write succeeds."""
    def __init__(self, context, prepared, placements, detached):
        self.prepared = prepared
        self.scene, self.layer = context.scene, context.view_layer
        self.active = self.layer.objects.active
        self.selected = set(context.selected_objects)
        self.local = {self.scene.collection, *self.scene.collection.children_recursive}
        self.restore_references = capture_references(self.scene)
        self.transforms = {ob: self.transform(ob) for ob in (*placements, *(ob for ob, _ in detached))}
        self.markers = {}
        for ob in placements:
            nwo = ob.nwo.id_properties_ensure().to_dict()
            flags = {name: ob[name] for name in (NEW, 'sapien_attachment_locks') if name in ob}
            if 'sapien_attachment_locks' in flags:
                flags['sapien_attachment_locks'] = tuple(flags['sapien_attachment_locks'])
            self.markers[ob] = (ob.name, set(ob.users_collection), nwo,
                                flags, ob.instance_type, ob.instance_collection,
                                tuple(ob.lock_location), tuple(ob.lock_rotation), tuple(ob.lock_scale))
        self.retired = []

    @staticmethod
    def transform(ob):
        return (ob.parent, ob.parent_type, ob.parent_bone, ob.matrix_parent_inverse.copy(), tuple(ob.location),
                tuple(ob.rotation_euler), tuple(ob.rotation_quaternion), tuple(ob.rotation_axis_angle), tuple(ob.scale))

    def retire(self, ob):
        self.retired.append(ob)
        ob.name = f'Foundry Retired Placement {ob.session_uid}'
        world = ob.matrix_world.copy()
        ob.parent = None
        ob.matrix_world = world
        for collection in self.local.intersection(ob.users_collection):
            collection.objects.unlink(ob)

    def finish(self):
        for ob in self.retired:
            if ob.users == 0:
                bpy.data.objects.remove(ob)

    def restore(self):
        self.prepared.rollback()
        # Free names first in case two placements exchanged scripted names.
        for ob, state in self.markers.items():
            if ob.name != state[0]:
                ob.name = f'Foundry Restoring Placement {ob.session_uid}'
        for ob, state in self.markers.items():
            name, memberships, nwo, flags, instance_type, instance_collection, locks_l, locks_r, locks_s = state
            ob.name = name
            for collection in memberships.difference(ob.users_collection):
                collection.objects.link(ob)
            for collection in set(ob.users_collection).difference(memberships):
                collection.objects.unlink(ob)
            raw = ob.nwo.id_properties_ensure()
            current = raw.to_dict()
            for prop in current.keys() - nwo.keys():
                del raw[prop]
            raw.update({prop: value for prop, value in nwo.items() if prop not in current or value != current[prop]})
            for flag in (NEW, 'sapien_attachment_locks'):
                if flag in flags:
                    ob[flag] = flags[flag]
                else:
                    ob.pop(flag, None)
            ob.instance_type, ob.instance_collection = instance_type, instance_collection
            ob.lock_location, ob.lock_rotation, ob.lock_scale = locks_l, locks_r, locks_s
        for ob, transform in self.transforms.items():
            (ob.parent, ob.parent_type, ob.parent_bone, ob.matrix_parent_inverse, ob.location,
             ob.rotation_euler, ob.rotation_quaternion, ob.rotation_axis_angle, ob.scale) = transform
        self.restore_references()
        self.layer.update()
        for ob in self.layer.objects:
            selected = ob in self.selected
            if ob.select_get(view_layer=self.layer) != selected:
                ob.select_set(selected, view_layer=self.layer)
        self.layer.objects.active = self.active


def reuse_placements(incoming, points, matches, managed_collections):
    """Apply the validated tag data to existing markers, keeping their Blender data."""
    from ...game.object_transform import key
    from . import attachments, node_poses

    managed = set(managed_collections)
    refreshed = []
    for stage, point in zip(incoming, points):
        ob = matches.get(stage, stage)
        parent = matches.get(stage.parent, stage.parent)
        if ob != stage:
            preview_changed = (
                key(utils.relative_path(ob.nwo.marker_game_instance_tag_name)) != key(point.definition)
                or ob.nwo.marker_game_instance_tag_variant_name.casefold() != stage.nwo.marker_game_instance_tag_variant_name.casefold())
            if preview_changed and ob.instance_collection is not None and ob.nwo.marker_instance:
                ob.instance_collection = None
                ob.instance_type = 'NONE'
                ob.nwo.marker_instance = False
            objects.apply_object_properties(ob.nwo, point, 'reach')
            ob.nwo.scenario_child_scenario = stage.nwo.scenario_child_scenario
            ob.nwo.pop(node_poses.POSE, None)
            ob.pop(NEW, None)
            destinations = set(stage.users_collection)
            for collection in destinations.difference(ob.users_collection):
                collection.objects.link(ob)
            for collection in managed.intersection(ob.users_collection).difference(destinations):
                collection.objects.unlink(ob)

            if parent is None and ob.parent is not None and ob.parent.nwo.marker_type != objects.SCENARIO_OBJECT:
                # A Blender-only grouping parent is allowed for a root placement.
                attachments.release(ob)
                ob.matrix_world = stage.matrix_world.copy()
                refreshed.append(ob)
                continue
            ob.parent_type, ob.parent_bone = 'OBJECT', ''
        ob.parent = parent
        if stage.nwo.get(attachments.MANAGED):
            if ob != stage:
                attachments.manage(ob, stage.matrix_parent_inverse.copy())
        else:
            attachments.release(ob)
            ob.matrix_parent_inverse = stage.matrix_parent_inverse.copy()
            ob.matrix_basis = stage.matrix_basis.copy()
        refreshed.append(ob)

    return refreshed


def collect(context, path, root):
    available = markers(context.scene, root)
    if not available and not context.scene.get(LEDGER) and not context.scene.nwo_device_groups.source:
        return [], []
    begin(context, path, root)
    ledger = json.loads(context.scene[LEDGER])
    documents, bindings = [], []
    allowed = sources(path, root)
    grouped = {source: [] for source in allowed}
    for ob in available:
        source = ob.nwo.scenario_object_source_scenario
        child = ob.nwo.scenario_child_scenario
        target = (root / source).resolve() if source else path.with_name(child.removesuffix('.scenario') + '.scenario') if child else path
        if target not in grouped:
            continue
        if ob.library is not None or ob.override_library is not None:
            raise ValueError(f'{ob.name}: make the scenario marker local before saving.')
        grouped[target].append(ob)
    for target, rows in grouped.items():
        state = ledger[str(target).casefold()]
        check_baseline_project(context.scene, target, root, state, rows)
        from . import attachments
        attachments.prepare(context, rows)
        with read_only_tags(), ScenarioDocument(target, tags_root=root, game='reach', must_exist=True) as doc:
            graph = context.evaluated_depsgraph_get()
            points = []
            for ob in rows:
                matrix = ob.evaluated_get(graph).matrix_world.copy()
                axes = matrix.to_3x3().normalized()
                if any(abs(axes.col[i].dot(axes.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2))):
                    raise ValueError(f'{ob.name}: scenario placements cannot store sheared transforms.')
                parent = ob.parent.evaluated_get(graph) if ob.parent is not None else None
                evaluated = SimpleNamespace(name=ob.name, nwo=ob.nwo, parent=parent, matrix_world=matrix)
                points.append(objects.object_placement(evaluated, 'reach', doc))
            points = tuple(points)
        from . import devices
        documents.append((target, tags.Edit(state['revision'], tuple(state['baseline']), points,
                                           tuple(ob.nwo.scenario_object_identifier for ob in rows if ob.get(NEW)),
                                           devices.edit_for(context.scene, target))))
        bindings.append((target, rows))
    from ..haloscript_dropped_placements import validate_export
    validate_export([ob for _, rows in bindings for ob in rows])
    return documents, bindings


def accept(context, saved, bindings, *, layout_source=None, placement_layout=None):
    previous = context.scene.get(LEDGER, '{}')
    ledger = json.loads(previous)
    old = []
    device_restores = []
    for (path, result), (_, rows) in zip(saved, bindings):
        from . import devices
        device_restores.append(devices.accept(context.scene, path, result.devices))
        state = ledger.setdefault(str(path).casefold(), {})
        state.update(revision=result.revision, baseline=result.baseline, project_scoped=True)
        for ob, identity in zip(rows, result.identifiers):
            old.append((ob, ob.nwo.scenario_object_identifier, ob.nwo.scenario_object_source_scenario))
            ob.nwo.scenario_object_identifier = identity.encode()
            ob.nwo.scenario_object_source_scenario = path.relative_to(Path(utils.get_tags_path()).resolve()).as_posix()
    if placement_layout is not None and (state := ledger.get(str(layout_source).casefold())) is not None:
        state['layout'] = placement_layout
    context.scene[LEDGER] = json.dumps(ledger)
    def restore():
        for undo in device_restores: undo()
        context.scene[LEDGER] = previous
        for ob, identity, source in old:
            ob.nwo.scenario_object_identifier, ob.nwo.scenario_object_source_scenario = identity, source
    return restore
