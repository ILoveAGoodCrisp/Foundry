"""Sapien's object categories and per-type editor folders, shared by all imports."""
import json
from functools import lru_cache
from pathlib import Path, PureWindowsPath

import bpy


ROOT = 'nwo_scenario_objects_root'
PATH = 'nwo_scenario_objects_path'
LABEL = 'nwo_scenario_objects_label'
SOURCE = 'nwo_scenario_objects_source'
PROJECT = 'nwo_scenario_objects_tags_root'

GROUPS = {
    'machines': 'Devices', 'controls': 'Devices', 'terminals': 'Devices',
    'light fixtures': 'Devices', 'dispensers': 'Devices',
    'equipment': 'Items', 'weapons': 'Items',
    'bipeds': 'Units', 'vehicles': 'Units', 'giants': 'Units',
}
ORDER = ('machines', 'controls', 'terminals', 'light fixtures', 'dispensers',
         'equipment', 'weapons', 'bipeds', 'vehicles', 'giants',
         'scenery', 'effect scenery', 'crates', 'creatures', 'sound scenery', 'spawners')


def source_key(source):
    return str(source).replace('\\', '/').casefold().removesuffix('.scenario')


def legacy_projects(scene):
    """An old root has only a relative path. Recover its project from saved baselines."""
    from .object_edits import LEDGER
    return _ledger_paths(scene.get(LEDGER, '{}'))


@lru_cache(maxsize=4)
def _ledger_paths(ledger):
    return tuple(Path(path) for path in json.loads(ledger))


def belongs_to_project(collection, tags_root, legacy):
    project = collection.get(PROJECT)
    if project:
        return Path(project) == tags_root
    relative = collection.get(SOURCE)
    if not relative:
        return True
    scenario = Path(relative + '.scenario')
    matches = [path for path in legacy if Path(*path.parts[-len(scenario.parts):]) == scenario]
    return not matches or matches == [tags_root / scenario]


def foreign_objects(scene, tags_root):
    """A relative scenario name alone cannot distinguish two projects."""
    root = Path(tags_root)
    legacy = legacy_projects(scene)
    return {ob for collection in scene.collection.children_recursive
            if collection.get(ROOT) and not belongs_to_project(collection, root, legacy)
            for ob in collection.all_objects}


class ObjectCollections:
    def __init__(self, scene, *, parent=None, source='', tags_root=None, created=None, reuse=True, record=None, blocks=()):
        from ... import utils
        tags_root = Path(tags_root or utils.get_tags_path())
        legacy = legacy_projects(scene)
        self.scene = scene
        self.created = created if created is not None else []
        parent = parent if parent is not None else scene.collection
        self.protected = set()
        for other in bpy.data.scenes:
            if other != scene:
                self.protected.update((other.collection, *other.collection.children_recursive))
        # A Live View launch can reuse the hierarchy of an imported scenario,
        # including an Objects root nested beneath the scenario collection.
        candidates = [c for c in (parent.children_recursive if parent == scene.collection else parent.children)
                      if c not in self.protected]
        self.root = next((c for c in candidates if reuse and c.get(ROOT)
                          and c.get(SOURCE) == source_key(source) and belongs_to_project(c, tags_root, legacy)), None)
        if self.root is None and reuse:
            legacy_names = {'Live Scenario Objects', 'Scenario Objects', f'{PureWindowsPath(str(source)).stem}_objects'}
            self.root = next((c for c in candidates if not c.get(ROOT) and c.name in legacy_names and c.all_objects
                              and all(ob.type == 'EMPTY' and ob.nwo.marker_type == '_connected_geometry_marker_type_scenario_object'
                                      and (source_key(ob.nwo.scenario_object_source_scenario) == source_key(source)
                                           or ob.nwo.get('game_view_map') == source_key(source))
                                      for ob in c.all_objects)), None)
            if self.root is not None:
                def set_value(name, value, custom=True):
                    if record is not None: record(self.root, name, value, custom=custom)
                    elif custom: self.root[name] = value
                    else: setattr(self.root, name, value)
                set_value(ROOT, True); set_value(SOURCE, source_key(source)); set_value(LABEL, 'Objects')
                set_value('nwo_scenario_object_placements', True)
                set_value('name', 'Objects', custom=False)
        if self.root is None:
            self.root = bpy.data.collections.new('Objects')
            self.created.append(self.root)
            self.root[ROOT] = True
            self.root[SOURCE] = source_key(source)
            self.root[LABEL] = 'Objects'
            self.root['nwo_scenario_object_placements'] = True
            parent.children.link(self.root)
        if not self.root.get(PROJECT):
            if record is not None:
                record(self.root, PROJECT, str(tags_root), custom=True)
            else:
                self.root[PROJECT] = str(tags_root)
        self.nodes = {c.get(PATH): c for c in self.root.children_recursive if c.get(PATH)}
        self.local = {scene.collection, *scene.collection.children_recursive}
        # Moving a marker must not change a different scene or a collection's
        # BSP/category/exclusion rules. Keep those additional memberships.
        for c in self.local:
            if c.nwo.type in {'region', 'permutation', 'exclude'}:
                self.protected.update((c, *c.children_recursive))
        # Create categories in Sapien order before adding placements. Avoid
        # unlinking/relinking existing branches, which resets view-layer state.
        for block in sorted(set(blocks), key=lambda b: (ORDER.index(b) if b in ORDER else len(ORDER), b)):
            self.collection(block)

    def collection(self, block, folder=''):
        owner = self.root
        path = []
        group = GROUPS.get(block)
        parts = [('GROUP', group)] if group else []
        parts.append(('TYPE', block))
        parts.extend(('FOLDER', part) for part in folder.split('/') if part)
        for kind, label in parts:
            path.append((kind, label))
            identity = json.dumps(path, separators=(',', ':'))
            node = self.nodes.get(identity)
            if node is None:
                node = bpy.data.collections.new(label)
                self.created.append(node)
                node[PATH] = identity
                node[LABEL] = label
                owner.children.link(node)
                self.nodes[identity] = node
                self.local.add(node)
            owner = node
        return owner

    def place(self, ob, block, folder='', *, keep_other_collections=False):
        """Return original memberships so a failed Live View launch can undo moves."""
        before = tuple(ob.users_collection)
        target = self.collection(block, folder)
        managed = {self.root, *self.nodes.values()} if keep_other_collections else self.local
        if ob.name not in target.objects:
            target.objects.link(ob)
        for old in before:
            if old != target and old in managed and old not in self.protected:
                old.objects.unlink(ob)
        return before

    def restore_names(self):
        # Refresh builds the replacement before removing the old hierarchy.
        # Once the old tree is gone its exact display names can be reused.
        for collection in (self.root, *self.nodes.values()):
            collection.name = collection[LABEL]
