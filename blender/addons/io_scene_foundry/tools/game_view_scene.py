"""Merge authored scenario placements into a Live View scene without replacing assets."""
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import bpy

from .. import utils
from ..game.object_transform import key
from ..scenario_object_identity import ObjectIdentifier
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_objects import supports_child_scenarios
from .scenario.objects import (SCENARIO_OBJECT, apply_object_properties,
                               object_import_matrix, read_scenario_objects)


def map_key(path):
    return key(str(path)).removesuffix('.scenario')


def address(identity, source):
    return identity.key, map_key(source)


def same_matrix(a, b):
    return all(abs(a[r][c]-b[r][c]) < (.001 if c == 3 else .0001)
               for r in range(4) for c in range(4))


def matrix_values(matrix):
    return [v for row in matrix for v in row]


def read_records(source, tags_root, game):
    """Read the entire scenario tree first; tag failures leave Blender untouched."""
    tags_root = Path(tags_root).resolve()
    records, visited = [], set()
    def visit(path):
        path = (tags_root / path).resolve()
        if not path.is_relative_to(tags_root):
            raise ValueError('Scenario references must be inside the project tags folder')
        if path in visited: return
        visited.add(path)
        with ScenarioDocument(path, tags_root=tags_root, game=game, must_exist=True) as doc:
            rows = read_scenario_objects(doc)
            records.append(rows)
            if supports_child_scenarios(game):
                for row in doc.block(doc.tag.root(), 'child scenarios'):
                    ref = doc.reference(row, 'child scenario' if game == 'halo1' else 'tag')
                    if ref is not None: visit(ref.RelativePathWithExtension)
    with read_only_tags():
        visit(source)
    return records


_UNSET = object()


@dataclass
class Prepared:
    scene: object
    previous_scene: object
    window: object
    new_scene: bool = False
    created: list = field(default_factory=list)
    collections: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    reused: int = 0
    ambiguous: int = 0
    geometry_errors: list = field(default_factory=list)
    markers: list = field(default_factory=list)
    ai_created: list = field(default_factory=list)
    collection_moves: list = field(default_factory=list)

    @property
    def message(self):
        text = f'{len(self.created)-len(self.ai_created)} scenario empties added; {self.reused} existing objects linked'
        if self.ai_created:text += f'; {len(self.ai_created)} AI spawn references'
        if self.ambiguous: text += f'; {self.ambiguous} ambiguous placements skipped'
        if self.geometry_errors: text += f'; {len(self.geometry_errors)} geometry previews unavailable'
        return text

    def rollback(self):
        for ob, memberships in reversed(self.collection_moves):
            for collection in memberships:
                if ob.name not in collection.objects: collection.objects.link(ob)
            for collection in tuple(ob.users_collection):
                if collection not in memberships: collection.objects.unlink(ob)
        for owner, name, old, custom in reversed(self.changed):
            if custom:
                if old is None: owner.pop(name, None)
                else: owner[name] = old
            elif old is _UNSET: owner.property_unset(name)
            else: setattr(owner, name, old)
        for ob in self.created: bpy.data.objects.remove(ob, do_unlink=True)
        for collection in reversed(self.collections): bpy.data.collections.remove(collection)
        if self.new_scene:
            if self.window.scene == self.scene: self.window.scene = self.previous_scene
            bpy.data.scenes.remove(self.scene)

    def set(self, owner, name, value, *, custom=False, initialize=False):
        if initialize and owner.is_property_set(name):
            return
        old = owner.get(name) if custom else getattr(owner, name)
        # IDProperty arrays must be copied before the backing property is replaced.
        if hasattr(old, 'to_list'): old = old.to_list()
        self.changed.append((owner, name, _UNSET if initialize else old, custom))
        if custom: owner[name] = value
        else: setattr(owner, name, value)


def merge(context, records, source, game, prepared=None, *, tags_root=None):
    """Reuse exact identities, recover unique legacy matches, add only missing rows."""
    prepared = prepared or Prepared(context.scene, context.scene, context.window)
    from .scenario.object_collections import ObjectCollections, ROOT, SOURCE, source_key, belongs_to_project, legacy_projects
    tags_root = Path(tags_root or utils.get_tags_path())
    legacy_sources = legacy_projects(context.scene)
    roots = [c for c in context.scene.collection.children_recursive if c.get(ROOT)]
    foreign = {ob for c in roots if not belongs_to_project(c, tags_root, legacy_sources) for ob in c.all_objects}
    markers = [ob for ob in context.scene.objects if ob not in foreign
               and ob.type == 'EMPTY' and ob.nwo.marker_type == SCENARIO_OBJECT
               and not ob.nwo.get('live_drop_kept', False)]
    saved, legacy = {}, []
    for ob in markers:
        try: identity = ObjectIdentifier.decode(ob.nwo.scenario_object_identifier)
        except ValueError: continue
        if identity is not None and ob.nwo.scenario_object_source_scenario:
            saved.setdefault(address(identity, ob.nwo.scenario_object_source_scenario), []).append(ob)
        elif not ob.nwo.scenario_object_identifier:
            legacy.append(ob)
    authored = Counter(address(p.identifier, p.source_scenario) for rows in records for p, _, _ in rows
                       if p.identifier is not None)
    planned = []
    legacy_claims = Counter()
    for rows in records:
        named = {index: (p, parent) for p, parent, index in rows if p.unique_name}
        for point, parent, name_index in rows:
            world = object_import_matrix(point, parent, named, game)
            identity = address(point.identifier, point.source_scenario) if point.identifier is not None else None
            matches = saved.get(identity, []) if identity is not None else []
            if not matches:
                matches = [ob for ob in legacy if key(utils.relative_path(ob.nwo.marker_game_instance_tag_name)) == key(point.definition)
                           and (not ob.nwo.scenario_object_source_scenario
                                or map_key(ob.nwo.scenario_object_source_scenario) == map_key(point.source_scenario))
                           and ob.nwo.scenario_object_unique_name == point.unique_name
                           and (ob.name.casefold() == point.name.casefold() if point.unique_name else same_matrix(ob.matrix_world, world))]
            if len(matches) == 1: legacy_claims[matches[0]] += 1
            planned.append((point, parent, name_index, rows, world, identity, matches))
    hierarchies = {}
    imported_sources = {c.get(SOURCE) for c in roots if belongs_to_project(c, tags_root, legacy_sources)}
    hierarchy_blocks = {}
    for point, *_ in planned:
        owner = source_key(point.source_scenario) if source_key(point.source_scenario) in imported_sources else source_key(source)
        hierarchy_blocks.setdefault(owner, set()).add(point.block)
    parents, objects = [], {}
    for point, parent, name_index, rows, world, identity, matches in planned:
        if (identity is None or authored[identity] != 1 or len(matches) > 1
                or len(matches) == 1 and legacy_claims[matches[0]] != 1):
            for ob in matches:
                if auto_link(ob, game, source):
                    prepared.set(ob.nwo, 'game_view_auto_link', False, custom=True)
            prepared.ambiguous += 1
            continue
        if matches:
            ob = matches[0]
            if key(utils.relative_path(ob.nwo.marker_game_instance_tag_name)) != key(point.definition):
                if auto_link(ob, game, source):
                    prepared.set(ob.nwo, 'game_view_auto_link', False, custom=True)
                prepared.ambiguous += 1
                continue
            prepared.reused += 1
            prepared.set(ob.nwo, 'scenario_object_identifier', point.identifier.encode())
            prepared.set(ob.nwo, 'scenario_object_source_scenario', point.source_scenario)
            if game == 'reach' and point.map_variant_parent is not None:
                prepared.set(ob.nwo, 'scenario_map_variant_parent', point.map_variant_parent, initialize=True)
            # Keep Blender's unsaved placement edits. Unchanged authored objects
            # adopt the current runtime pose when their first link resolves.
            preserve = not same_matrix(ob.matrix_world, world)
        else:
            ob = bpy.data.objects.new(point.name, None)
            prepared.created.append(ob)
            ob.empty_display_type = 'ARROWS'
            from ..import_transform import distance
            ob.empty_display_size = distance(.2)
            apply_object_properties(ob.nwo, point, game)
            ob.nwo.export_this = False
            ob.nwo['game_view_proxy'] = True
            ob.matrix_world = world
            preserve = False
        # Reuse a child's imported hierarchy when it already exists. A fresh
        # Live View scene can group all sources in the main Objects tree.
        owner_source = point.source_scenario if source_key(point.source_scenario) in imported_sources else source
        owner_key = source_key(owner_source)
        hierarchy = hierarchies.get(owner_key)
        if hierarchy is None:
            hierarchy = ObjectCollections(context.scene, source=owner_source, tags_root=tags_root, created=prepared.collections,
                                          record=prepared.set, blocks=hierarchy_blocks[owner_key])
            hierarchies[owner_key] = hierarchy
        memberships = hierarchy.place(ob, point.block, ob.nwo.scenario_editor_folder)
        if matches: prepared.collection_moves.append((ob, memberships))
        prepared.set(ob.nwo, 'game_view_map', map_key(source), custom=True)
        prepared.set(ob.nwo, 'game_view_game', game, custom=True)
        prepared.set(ob.nwo, 'game_view_initial_matrix', matrix_values(ob.matrix_world), custom=True)
        prepared.set(ob.nwo, 'game_view_preserve_pose', preserve, custom=True)
        # H1 has no globally unique authored name in Blender: another scene
        # may already own it. Its guarded placement identity avoids .001 names.
        prepared.set(ob.nwo, 'game_view_use_identifier', game == 'halo1', custom=True)
        prepared.set(ob.nwo, 'game_view_auto_link', parent < 0, custom=True)
        prepared.markers.append(ob)
        if point.unique_name: objects[(id(rows), name_index)] = ob
        if ob in prepared.created: parents.append((ob, parent, id(rows)))
    for ob, parent, group in parents:
        owner = objects.get((group, parent))
        if owner is not None:
            world = ob.matrix_world.copy()
            ob.parent = owner
            ob.matrix_world = world
    context.view_layer.update()
    return prepared


def auto_link(ob, game, scenario):
    return (ob.nwo.get('game_view_auto_link', False)
            and ob.nwo.get('game_view_game') == game
            and ob.nwo.get('game_view_map') == map_key(scenario))


def preserve_pose(ob):
    """Consume the initial preference only while the marker still has that pose."""
    original = ob.nwo.get('game_view_initial_matrix')
    return bool(ob.nwo.get('game_view_preserve_pose', False) and original is not None
                and all(abs(a-b) < 1e-5 for a,b in zip(matrix_values(ob.matrix_world), original)))


def prepare(context, source, tags_root, game, *, new_scene=False, geometry=False,ai_points=False,sync_objects=True,
            cubemap_points=False):
    records = read_records(source, tags_root, game) if sync_objects else []
    if ai_points and game == 'reach' and not new_scene:
        from .scenario.ai import has_placement_draft
        ai_points = not has_placement_draft(context.scene, tags_root, source)
    if ai_points:
        from ..tags.scenario_ai import read as read_ai
        ai_catalog=read_ai(tags_root,source,game)
    previous, window = context.scene, context.window
    scene = previous
    if new_scene: scene = bpy.data.scenes.new(f'Live {Path(source).stem}')
    prepared = Prepared(scene, previous, window, new_scene)
    try:
        if new_scene:
            settings = utils.get_scene_props()
            for name in ('scale', 'forward_direction', 'scene_project', 'scene_project_id', 'scene_project_snapshot'):
                setattr(scene.nwo, name, getattr(settings, name))
            scene.nwo.asset_type = 'scenario'
            scene.nwo['game_view_scene'] = True
            window.scene = scene
        with context.temp_override(scene=scene, view_layer=window.view_layer):
            if ai_points and game == 'reach':
                from .scenario import ai_authoring
                root = Path(tags_root).resolve()
                ai_authoring.check_scenario_switch(context, (root / source).resolve(), root)
            if sync_objects:merge(context, records, source, game, prepared, tags_root=tags_root)
            if sync_objects and game == 'reach':
                from .scenario import object_edits
                prepared.set(scene, object_edits.LEDGER, scene.get(object_edits.LEDGER, '{}'), custom=True)
                object_edits.begin(context, source, Path(tags_root).resolve())
            if ai_points:
                from .scenario.ai import import_catalog
                before=set(bpy.data.collections)
                prepared.ai_created=import_catalog(context,ai_catalog)
                prepared.created.extend(prepared.ai_created)
                prepared.collections.extend(set(bpy.data.collections)-before)
                if game == 'reach':
                    for name in ('source', 'root', 'revision', 'baseline', 'data'):
                        draft = context.scene.nwo_ai_authoring
                        prepared.set(draft, name, getattr(draft, name))
                    ai_authoring.begin(context, (Path(tags_root) / source).resolve(), Path(tags_root).resolve(), ai_catalog)
            if cubemap_points:
                from .scenario import cubemaps
                root = Path(tags_root).resolve()
                path = (root / source).resolve()
                before = set(bpy.data.collections)
                cubemaps.load(context, path, root, game)
                collections = set(bpy.data.collections) - before
                prepared.collections.extend(collections)
                prepared.created.extend(ob for collection in collections for ob in collection.objects)
            if geometry:
                from .importer import import_game_instance_geometry
                for ob in prepared.markers:
                    if ob.instance_collection is not None or any(child.type in {'MESH','ARMATURE'} for child in ob.children):continue
                    try: import_game_instance_geometry(context, ob)
                    except Exception as exc: prepared.geometry_errors.append(f'{ob.name}: {exc}')
        return prepared
    except Exception:
        prepared.rollback()
        raise
