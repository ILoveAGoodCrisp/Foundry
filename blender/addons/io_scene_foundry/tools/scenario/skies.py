"""Sky palette and BSP defaults in Halo BSP & Clusters."""
from contextlib import nullcontext
from functools import lru_cache
import json
from itertools import zip_longest
from pathlib import Path
from textwrap import wrap
from time import monotonic
from uuid import uuid4

import bpy

from ...tags import scenario_skies as tags
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import workspaces


baseline = lru_cache(maxsize=16)(tags.decode)
_legacy = None


def draft_for(scene):
    return getattr(scene, 'nwo_scenario_skies', None)


def dirty(scene):
    from .. import game_view
    controller = getattr(game_view._live, 'sapien_sync', None)
    sampler = getattr(controller, 'skies', None)
    if sampler and controller.view.scene == scene:
        sampler.dirty = True
        sampler.due = monotonic() + .12


def changed(self, _context):
    dirty(self.id_data)


def value(draft):
    return tags.Catalog(tuple(tags.Sky(row.scenery, row.texture, row.scale, row.speed,
                                      row.direction, row.object_name, row.active_bsps, row.label or None)
                              for row in draft.skies),
                        tuple(tags.Bsp(row.path, row.default) for row in draft.bsps))


def slot_order(draft):
    return tuple(json.loads(draft.order)) if draft.order else ()


def saved_slots(draft):
    count = len(baseline(draft.baseline).skies)
    slots = tuple(json.loads(draft.saved_slots)) if draft.saved_slots else tuple(range(count))
    if len(slots) != count or len(set(slots)) != count:
        raise ValueError('The saved sky slot identities changed. Reload BSP & Cluster Data.')
    return slots


def authored_slots(draft):
    saved = saved_slots(draft)
    order = slot_order(draft)
    slots = tuple(saved[i] for i in order) if order else saved
    count = len(draft.skies)
    next_slot = max(saved, default=-1) + 1
    return slots[:count] + tuple(range(next_slot, next_slot + max(0, count - len(saved))))


def original_slot(draft):
    order = slot_order(draft)
    return order[draft.sky_index] if 0 <= draft.sky_index < len(order) else draft.sky_index


def saved_baseline(scene, draft):
    previous = baseline(draft.baseline)
    if not any(sky.name >= 0 and sky.label is None for sky in previous.skies):
        return previous
    from . import save_history
    from ...tags.scenario_save_history import current, transaction
    path = Path(draft.source)
    if current():
        return tags.with_saved_labels(previous, tags.catalog(path, draft.root))
    try:
        stamp = path.stat()
        stamp = stamp.st_mtime_ns, stamp.st_size
    except OSError:
        stamp = None
    signature = (scene.session_uid, draft.source, draft.root, draft.baseline, save_history.epoch(scene, path), stamp)
    global _legacy
    if _legacy is None or _legacy[0] != signature:
        with transaction(save_history.floor_reads(scene, path)):
            _legacy = signature, tags.with_saved_labels(previous, tags.catalog(path, draft.root))
    return _legacy[1]


def edit_for(context, path, root, *, include_unchanged=False):
    draft = draft_for(context.scene)
    if not draft or (draft.source, draft.root) != (str(path), str(root)):
        return None
    previous = saved_baseline(context.scene, draft)
    order = slot_order(draft)
    authored = tags.with_saved_labels(value(draft), tags.reordered(previous, order))
    desired = tags.validate(tags.Edit(previous, authored, order))
    return tags.Edit(previous, desired, order) if include_unchanged or desired != previous or order else None


def protects(context, path, root, reload):
    draft = draft_for(context.scene)
    return bool(draft and draft.source and (reload or (draft.source, draft.root) != (str(path), str(root)))
                and (draft.order or value(draft) != baseline(draft.baseline)))


def load(context, path, root, *, reload=False, discard=False):
    draft = draft_for(context.scene)
    identity = str(path), str(root)
    if draft is None or ((draft.source, draft.root) == identity and not reload):
        return
    if not discard and protects(context, path, root, reload):
        raise ValueError('Save sky edits or confirm discarding them before reloading.')
    saved = tags.catalog(path, root)
    if reload and (draft.source, draft.root) == identity:
        from . import save_history
        save_history.forget_external(context.scene, path)
    populate(draft, identity, saved)


def populate(draft, identity, source, *, selected=(0, 0)):
    if (draft.source, draft.root) != identity:
        draft.order_epoch = ''
        draft.saved_slots = ''
    elif draft.baseline and baseline(draft.baseline) != source:
        # An explicit reload can change the meaning of every saved slot.
        draft.saved_slots = ''
        draft.order_epoch = uuid4().hex
    draft.source, draft.root = identity
    draft.baseline = tags.encode(source)
    draft.order = ''
    draft.skies.clear()
    draft.bsps.clear()
    for row in source.skies:
        load_sky(draft.skies.add(), row)
    for row in source.bsps:
        item = draft.bsps.add()
        item.path, item.default = row.path, row.default
    draft.sky_index = min(max(0, selected[0]), len(draft.skies) - 1)
    draft.bsp_index = min(max(0, selected[1]), len(draft.bsps) - 1)
    dirty(draft.id_data)


def load_sky(item, sky):
    item.scenery, item.texture = sky.scenery, sky.texture
    item.scale, item.speed, item.direction = sky.parameters
    item.object_name, item.active_bsps = sky.name, sky.active_bsps
    item.label = sky.label or ''


def selected_sky_token(draft):
    index = draft.sky_index
    if not 0 <= index < len(draft.skies):
        return ''
    row = draft.skies[index]
    return repr((draft.id_data.session_uid, draft.root, draft.source, index, len(draft.skies), draft.order, row.as_pointer(),
                 row.scenery, row.texture, row.scale, row.speed, row.direction, row.object_name, row.active_bsps, row.label))


def asset_sync_plan(scene, path, root, edit):
    """Keep separately authored asset paths when only the editor changed a different slot."""
    settings = scene.nwo
    if edit is None or not settings.skies_authored_from_blender or not source_asset_matches(scene, path, root):
        return None
    old = tuple(row.scenery for row in edit.before.skies)
    new = tuple(row.scenery for row in edit.after.skies)
    if old == new:
        return None
    asset = tags.AssetPaths.from_paths(row.path for row in settings.scenario_skies).paths
    merged = merge_asset_paths(old, asset, new, 'Halo BSP & Clusters')
    return merged if merged != asset else None


def source_asset_matches(scene, path, root):
    from ... import utils

    settings = scene.nwo
    if settings.asset_type != 'scenario' or not settings.sidecar_path:
        return False
    project = utils.get_project(settings.scene_project)
    if not project or Path(project.tags_directory).resolve() != root:
        return False
    asset_dir, asset_name = utils.get_asset_info(settings.sidecar_path)
    return (root / asset_dir / asset_name).with_suffix('.scenario').resolve() == path


def remap_source_sky_faces(scene, destination):
    from array import array
    from ... import utils
    from ..set_sky_permutation_index import sky_material

    def replacement(material):
        if material and material.name.casefold().startswith('+sky'):
            return destination.get(utils.get_sky_perm(material))

    objects = {}
    for ob in scene.objects:
        if (ob.type == 'MESH' and ob.nwo.export_this
                and ob.nwo.mesh_type == '_connected_geometry_mesh_type_structure'):
            objects.setdefault(ob.data, []).append(ob)
    data_updates, object_updates = [], []
    attribute_name = 'bungie_sky_permutation_index'
    for mesh, owners in objects.items():
        slots = [(i, slot) for i, material in enumerate(mesh.materials) if (slot := replacement(material)) is not None]
        values = None
        attr = mesh.attributes.get(attribute_name)
        if attr is not None and attr.domain == 'FACE':
            if attr.data_type not in {'INT', 'INT8', 'FLOAT'}:
                raise ValueError(f'{mesh.name}: {attribute_name} must be a numeric face attribute.')
            values = array('f' if attr.data_type == 'FLOAT' else 'i', [0]) * len(attr.data)
            attr.data.foreach_get('value', values)
            if any(value in destination for value in values):
                values = array(values.typecode, (destination.get(value, value) for value in values))
            else:
                values = None
        overrides = [(ob, i, slot) for ob in owners for i, material in enumerate(ob.material_slots)
                     if material.link == 'OBJECT' and (slot := replacement(material.material)) is not None]
        if not slots and values is None and not overrides:
            continue
        if any(ob.library or ob.override_library or len(ob.users_scene) != 1 for ob in owners):
            raise ValueError(f'{mesh.name} belongs to a linked object or another scene. Make the sky assignment local before moving it.')
        if slots or values is not None:
            data_updates.append((mesh, owners, slots, values))
        object_updates.extend(overrides)
    if not data_updates and not object_updates:
        return
    users = {}
    changing_meshes = {mesh for mesh, _, _, _ in data_updates}
    for ob in bpy.data.objects:
        if ob.type == 'MESH' and ob.data in changing_meshes:
            users[ob.data] = users.get(ob.data, 0) + 1
    for mesh, owners, slots, values in data_updates:
        if mesh.library or users.get(mesh, 0) > len(owners):
            mesh = mesh.copy()
            for ob in owners:
                ob.data = mesh
        for index, slot in slots:
            mesh.materials[index] = sky_material(slot)
        if values is not None:
            mesh.attributes[attribute_name].data.foreach_set('value', values)
        mesh.update()
    for ob, index, slot in object_updates:
        ob.material_slots[index].material = sky_material(slot)


def merge_asset_paths(old, asset, new, other):
    """Merge by published slot. An empty slot is distinct from a removed slot."""
    result = []
    for i, (base, authored, edited) in enumerate(zip_longest(old, asset, new)):
        if edited == base:
            result.append(authored)
        elif authored == base or authored == edited:
            result.append(edited)
        else:
            raise ValueError(f'Sky slot {i} has different scenery in Scenario Properties and {other}. Reconcile this slot before saving.')
    if None in result and any(p is not None for p in result[result.index(None):]):
        raise ValueError('Removing these sky slots would shift new slots in the asset. Reconcile the two sky lists before saving.')
    return tuple(p for p in result if p is not None)


def apply_asset_paths(settings, paths):
    slots = settings.scenario_skies
    for i, path in enumerate(paths):
        item = slots[i] if i < len(slots) else slots.add()
        if Path(item.path).as_posix().casefold() != (path or '.'):
            item.imported_collection = None
            item.path = path
    for i in range(len(slots) - 1, len(paths) - 1, -1):
        slots.remove(i)
    settings.active_scenario_sky_index = min(settings.active_scenario_sky_index, max(0, len(slots) - 1))


def accept_saved(scene, path, root, result, asset_paths=None):
    draft = draft_for(scene)
    if result is None or draft is None or (draft.source, draft.root) != (str(path), str(root)):
        return lambda: None
    previous = draft.baseline
    previous_order, previous_slots = draft.order, draft.saved_slots
    slots = authored_slots(draft)
    if asset_paths is not None:
        settings = scene.nwo
        asset_before = [(item.path, item.imported_collection) for item in settings.scenario_skies]
        active_before = settings.active_scenario_sky_index
        apply_asset_paths(settings, asset_paths)
    draft.baseline = tags.encode(result)
    draft.order = ''
    extra = max(slots, default=-1) + 1
    if len(slots) < len(result.skies):
        slots += tuple(range(extra, extra + len(result.skies) - len(slots)))
    slots = slots[:len(result.skies)]
    draft.saved_slots = json.dumps(slots) if slots != tuple(range(len(slots))) else ''
    recovered = []
    for index, (item, saved) in enumerate(zip(draft.skies, result.skies)):
        if item.object_name != saved.name or (not item.label and saved.label):
            recovered.append((index, item.object_name, item.label))
            item.object_name = saved.name
            item.label = item.label or saved.label or ''
    dirty(scene)

    def restore():
        if asset_paths is not None:
            apply_asset_paths(settings, [path for path, _ in asset_before])
            for item, (original, collection) in zip(settings.scenario_skies, asset_before):
                item.path, item.imported_collection = original, collection
            settings.active_scenario_sky_index = active_before
        draft.baseline = previous
        draft.order, draft.saved_slots = previous_order, previous_slots
        for index, name, label in recovered:
            draft.skies[index].object_name = name
            draft.skies[index].label = label
        dirty(scene)
    return restore


class NWO_ScenarioSky(bpy.types.PropertyGroup):
    scenery: bpy.props.StringProperty(update=changed)
    texture: bpy.props.StringProperty(update=changed)
    scale: bpy.props.FloatProperty(name='Cloud Scale', update=changed,
        description='Cloud texture mapping in Halo world units')
    speed: bpy.props.FloatProperty(name='Cloud Speed', update=changed)
    direction: bpy.props.FloatProperty(name='Cloud Direction (°)', soft_min=0, soft_max=360, update=changed)
    object_name: bpy.props.IntProperty(default=-1)
    active_bsps: bpy.props.IntProperty(default=0)
    label: bpy.props.StringProperty(name='Object Name', update=changed)


class NWO_BspDefaultSky(bpy.types.PropertyGroup):
    path: bpy.props.StringProperty()
    default: bpy.props.IntProperty(default=-1, update=changed)


class NWO_ScenarioSkies(bpy.types.PropertyGroup):
    source: bpy.props.StringProperty()
    root: bpy.props.StringProperty()
    baseline: bpy.props.StringProperty()
    order: bpy.props.StringProperty(options={'HIDDEN'})
    order_epoch: bpy.props.StringProperty(options={'HIDDEN'})
    saved_slots: bpy.props.StringProperty(options={'HIDDEN'})
    skies: bpy.props.CollectionProperty(type=NWO_ScenarioSky)
    bsps: bpy.props.CollectionProperty(type=NWO_BspDefaultSky)
    sky_index: bpy.props.IntProperty(default=-1)
    bsp_index: bpy.props.IntProperty(default=-1)


class NWO_OT_ChooseScenarioSkyTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_sky_tag'
    bl_label = 'Choose Sky Tag'
    bl_options = {'UNDO', 'INTERNAL'}
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    index: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    add: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cloud: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source)

    def invoke(self, context, _event):
        draft = draft_for(context.scene)
        self.index, self.source = draft.sky_index, draft.source
        if self.clear:
            return self.execute(context)
        prop = 'texture' if self.cloud else 'scenery'
        current = getattr(draft.skies[self.index], prop) if not self.add and 0 <= self.index < len(draft.skies) else ''
        self.filter_glob = '*.bitmap' if self.cloud else '*.scenery'
        self.filepath = str(Path(draft.root) / current) if current else draft.root + '\\'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            if self.source and self.source != draft.source:
                raise ValueError('The scenario changed while choosing the tag.')
            index = self.index if self.index >= 0 else draft.sky_index
            if not self.add and not 0 <= index < len(draft.skies):
                raise ValueError('Select a sky slot.')
            if self.clear:
                if not self.cloud or self.add:
                    raise ValueError('The sky slot needs a scenery tag.')
                draft.skies[index].texture = ''
                return {'FINISHED'}
            root = Path(draft.root)
            relative = Path(self.filepath).absolute().relative_to(root).as_posix()
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=root, game='reach', must_exist=True) as doc:
                path = tags.checked_reference(doc, relative, int(self.cloud))
            if self.add:
                if self.cloud or len(draft.skies) >= tags.LIMIT:
                    raise ValueError('The sky palette is full.')
                load_sky(draft.skies.add(), tags.Sky(path))
                draft.sky_index = len(draft.skies) - 1
            else:
                setattr(draft.skies[index], 'texture' if self.cloud else 'scenery', path)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_DuplicateScenarioSky(bpy.types.Operator):
    bl_idname = 'nwo.duplicate_scenario_sky'
    bl_label = 'Duplicate Sky Slot'
    bl_description = 'Append an unnamed sky using the selected scenery, cloud texture and cloud settings'
    bl_options = {'UNDO', 'INTERNAL'}

    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        if not draft or not draft.source or not 0 <= draft.sky_index < len(draft.skies):
            cls.poll_message_set('Select a sky slot.')
            return False
        if len(draft.skies) >= tags.LIMIT:
            cls.poll_message_set(f'The {tags.LIMIT} sky slots are in use.')
            return False
        if not draft.skies[draft.sky_index].scenery:
            cls.poll_message_set('Choose a scenery tag for this sky before duplicating it.')
            return False
        return True

    def execute(self, context):
        draft = draft_for(context.scene)
        if self.target and self.target != selected_sky_token(draft):
            self.report({'ERROR'}, 'The selected sky slot changed. Choose the slot again.')
            return {'CANCELLED'}
        row = draft.skies[draft.sky_index]
        # Reach associates object names and BSP activation with the original slot.
        copy = tags.Sky(row.scenery, row.texture, row.scale, row.speed, row.direction)
        current = value(draft)
        try:
            desired = tags.validate(tags.Edit(current, tags.Catalog((*current.skies, copy), current.bsps)))
        except (TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        load_sky(draft.skies.add(), desired.skies[-1])
        draft.sky_index = len(draft.skies) - 1
        dirty(context.scene)
        return {'FINISHED'}


class NWO_OT_RenameScenarioSky(bpy.types.Operator):
    bl_idname = 'nwo.rename_scenario_sky'
    bl_label = 'Set Sky Name'
    bl_description = 'Set the scenario object name for this sky'
    bl_options = {'UNDO', 'INTERNAL'}
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    label: bpy.props.StringProperty(name='Object Name', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source and 0 <= draft.sky_index < len(draft.skies)
                    and draft.skies[draft.sky_index].scenery)

    def checked(self, context, new_label=None):
        from . import save_history
        from ...tags.scenario_save_history import current, transaction
        draft = draft_for(context.scene)
        if self.target and self.target != selected_sky_token(draft):
            raise ValueError('The selected sky slot changed. Reopen its name.')
        index = draft.sky_index
        path = Path(draft.source)
        scope = nullcontext() if current() else transaction(save_history.floor_reads(context.scene, path))
        with scope, read_only_tags(), ScenarioDocument(path, tags_root=draft.root, game='reach', must_exist=True) as doc:
            disk = tags.read(doc)
            saved = tags.with_saved_labels(baseline(draft.baseline), disk)
            if saved != disk:
                raise ValueError('The saved sky palette or BSP defaults changed. Reload BSP & Cluster Data.')
            saved_index = original_slot(draft)
            old = saved.skies[saved_index] if saved_index < len(saved.skies) else tags.Sky('')
            label = draft.skies[index].label or old.label or ''
            if new_label is not None:
                if old.name >= 0:
                    tags.preflight_rename(doc, saved, saved_index, new_label)
                else:
                    from ...tags.scenario_sky_names import check_available
                    check_available(doc, new_label)
        if new_label is not None and any(i != index and item.label and
                item.label.casefold() == new_label.casefold()
                for i, item in enumerate(draft.skies)):
            raise ValueError('The new name is also used by another sky in the draft.')
        return saved, label

    def invoke(self, context, _event):
        try:
            _, self.label = self.checked(context)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.target = selected_sky_token(draft_for(context.scene))
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        draft = draft_for(context.scene)
        try:
            saved, _ = self.checked(context, self.label)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        # Older .blend files stored only the native name index.
        draft.baseline = tags.encode(saved)
        for item, original in zip(draft.skies, tags.reordered(saved, slot_order(draft)).skies):
            if not item.label and original.label:
                item.label = original.label
        draft.skies[draft.sky_index].label = self.label
        return {'FINISHED'}


class NWO_OT_EditScenarioDefaultSky(bpy.types.Operator):
    bl_idname = 'nwo.scenario_default_sky'
    bl_label = 'Set BSP Default Sky'
    bl_description = 'Edit the fallback sky for clusters that inherit the BSP default'
    bl_options = {'UNDO', 'INTERNAL'}
    action: bpy.props.EnumProperty(items=(('ASSIGN', 'Assign', ''), ('CLEAR', 'Clear', ''),
                                         ('DISCARD', 'Remove Sky Slot', '')))

    @classmethod
    def poll(cls, context):
        return NWO_OT_ChooseScenarioSkyTag.poll(context)

    def execute(self, context):
        draft = draft_for(context.scene)
        selected = draft.sky_index
        if self.action == 'DISCARD':
            if not 0 <= selected < len(draft.skies):
                return {'CANCELLED'}
            saved = baseline(draft.baseline)
            if selected < len(saved.skies):
                try:
                    if draft.order:
                        raise ValueError('Save the sky order before removing a published slot.')
                    if selected != len(draft.skies) - 1:
                        raise ValueError('Remove sky slots from the end of the saved palette to preserve existing indices.')
                    current = value(draft)
                    after = tags.Catalog(current.skies[:-1], current.bsps)
                    tags.validate(tags.Edit(saved, after))
                    with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root,
                                                            game='reach', must_exist=True) as doc:
                        tags.check_removed(doc, tags.Edit(saved, after))
                except (OSError, RuntimeError, ValueError) as exc:
                    self.report({'ERROR'}, str(exc))
                    return {'CANCELLED'}
            draft.skies.remove(selected)
            draft.sky_index = min(selected, len(draft.skies) - 1)
            for bsp in draft.bsps:
                if bsp.default >= selected:
                    bsp.default = -1 if bsp.default == selected else bsp.default - 1
            dirty(context.scene)
        else:
            if not 0 <= draft.bsp_index < len(draft.bsps):
                return {'CANCELLED'}
            if self.action == 'ASSIGN' and not 0 <= selected < len(draft.skies):
                return {'CANCELLED'}
            draft.bsps[draft.bsp_index].default = selected if self.action == 'ASSIGN' else -1
        return {'FINISHED'}


class NWO_OT_MoveScenarioSky(bpy.types.Operator):
    bl_idname = 'nwo.move_scenario_sky'
    bl_label = 'Move Sky Slot'
    bl_description = 'Move the selected sky and remap its defaults, compiled uses and live instances'
    bl_options = {'UNDO', 'INTERNAL'}

    direction: bpy.props.EnumProperty(items=(('UP', 'Up', ''), ('DOWN', 'Down', '')))

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(context.mode == 'OBJECT' and draft and draft.source and draft.baseline
                    and 0 <= draft.sky_index < len(baseline(draft.baseline).skies))

    def execute(self, context):
        draft = draft_for(context.scene)
        count = len(baseline(draft.baseline).skies)
        index = draft.sky_index
        target = index + (-1 if self.direction == 'UP' else 1)
        if not 0 <= target < min(count, len(draft.skies)):
            return {'CANCELLED'}
        order = list(slot_order(draft) or range(count))
        if len(draft.skies) < count:
            self.report({'ERROR'}, 'Save the pending slot removal before changing the sky order.')
            return {'CANCELLED'}
        try:
            if source_asset_matches(context.scene, Path(draft.source), Path(draft.root)):
                remap_source_sky_faces(context.scene, {index: target, target: index})
        except ValueError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        order[index], order[target] = order[target], order[index]
        draft.skies.move(index, target)
        draft.sky_index = target
        for bsp in draft.bsps:
            if bsp.default in (index, target):
                bsp.default = target if bsp.default == index else index
        draft.order = json.dumps(order) if order != list(range(count)) else ''
        dirty(context.scene)
        return {'FINISHED'}


class NWO_OT_RetrySkySync(bpy.types.Operator):
    bl_idname = 'nwo.retry_sky_sync'
    bl_label = 'Retry Sky Sync'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        from .ai_authoring import live_controller
        controller = live_controller(context)
        if controller is None or controller.failed:
            return {'CANCELLED'}
        controller.skies.restore()
        return {'FINISHED'}


class NWO_OT_InspectScenarioSkyUsage(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_sky_usage'
    bl_label = 'Inspect Saved Sky Usage'
    bl_description = 'Find the saved BSP defaults, compiled clusters and generated visibility that use this sky slot'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(draft and draft.source and 0 <= draft.sky_index < len(baseline(draft.baseline).skies))

    def invoke(self, context, _event):
        draft = draft_for(context.scene)
        try:
            self.usage = tags.inspect_usage(draft.source, draft.root, original_slot(draft), expected=baseline(draft.baseline))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=540)

    def draw(self, _context):
        usage = self.usage
        self.layout.label(text=f'Saved Sky Slot {usage.index} · {Path(usage.sky.scenery).stem or "Unassigned"}', icon='WORLD')
        if usage.object_name:
            self.layout.label(text=f'Object Name · {usage.object_name}')
        bsps = self.layout.box()
        bsps.label(text='BSP Assignments')
        entries = [bsp for bsp in usage.bsps if bsp.default or bsp.active or bsp.explicit_clusters
                   or bsp.inherited_clusters or bsp.owner_cluster >= 0 or bsp.error]
        if not entries:
            bsps.label(text='No saved BSP assignments')
        for bsp in entries:
            name = Path(bsp.path).stem if bsp.path else 'Missing BSP'
            row = bsps.row(align=True)
            row.label(text=name, icon='MESH_DATA')
            details = []
            if bsp.default:
                details.append('Default')
            if bsp.active:
                details.append('Active Mask')
            if bsp.explicit_clusters:
                details.append(f'{bsp.explicit_clusters} explicit')
            if bsp.inherited_clusters:
                details.append(f'{bsp.inherited_clusters} inherited')
            if bsp.owner_cluster >= 0:
                details.append(f'Owner cluster {bsp.owner_cluster}')
            if details:
                row.label(text=' · '.join(details))
            if bsp.error:
                for i, line in enumerate(wrap(bsp.error, width=76)):
                    bsps.label(text=line, icon='ERROR' if i == 0 else 'NONE')
        visibility = self.layout.box()
        visibility.label(text='Generated Visibility')
        if not usage.visibility:
            visibility.label(text='No saved visibility entries')
        for use in usage.visibility:
            names = ', '.join(use.zones) or f'Visibility Entry {use.index}'
            for line in wrap(names, width=76):
                visibility.label(text=line)
            visibility.label(text=f'{use.attached} attached · {use.visible} visible')
            if use.multi_sky_flags:
                count = use.multi_sky_flags
                clusters = 'cluster' if count == 1 else 'clusters'
                visibility.label(text=f'Multiple skies visible from {count} {clusters}')


def sky_label(draft, index):
    if not 0 <= index < len(draft.skies):
        return 'None'
    sky = draft.skies[index]
    name = sky.label or Path(sky.scenery).stem or 'Unassigned'
    return f'{index} · {name}'


@lru_cache(maxsize=16)
def sky_zone_items(encoded):
    # Blender requests these through OperatorProperties, including during draw.
    return [(uid, name, '') for uid, name in json.loads(encoded)]


class NWO_OT_ZoneSetSkyDefaults(bpy.types.Operator):
    bl_idname = 'nwo.zone_set_sky_defaults'
    bl_label = 'Set BSP Defaults by Zone Set'
    bl_description = 'Change the default sky for every BSP in a zone set, including BSPs shared with other sets'
    bl_options = {'UNDO'}

    @staticmethod
    def inputs(context):
        from . import zone_sets
        skies = draft_for(context.scene)
        zones = zone_sets.draft_for(context.scene)
        if not skies or not zones or not zones.baseline or (zones.source, zones.tags_root) != (skies.source, skies.root):
            raise ValueError('Load sky and zone-set data for the same scenario.')
        members = tuple((r.uid, r.name, r.bsps & 0xffffffff) for r in zones.sets)
        return skies, zones, members

    def zone_items(self, context):
        if context is None:
            return ()
        try:
            _, _, members = NWO_OT_ZoneSetSkyDefaults.inputs(context)
        except ValueError:
            return ()
        return sky_zone_items(json.dumps([(uid, name) for uid, name, mask in members if mask]))

    zone: bpy.props.EnumProperty(name='Zone Set', items=zone_items, options={'SKIP_SAVE'})
    action: bpy.props.EnumProperty(name='Default Sky', items=(
        ('ASSIGN', 'Use Selected Sky', ''), ('CLEAR', 'Clear Default', '')), options={'SKIP_SAVE'})

    def reviewed(self, skies, members):
        return (skies.id_data.session_uid, skies.source, skies.root, selected_sky_token(skies),
                tuple((bsp.path, bsp.default) for bsp in skies.bsps), members)

    def assignments(self, skies, members):
        mask = next((mask for uid, _, mask in members if uid == self.zone), 0)
        if not mask or mask >> len(skies.bsps):
            raise ValueError('Choose a zone set with valid BSP membership.')
        target = -1
        if self.action == 'ASSIGN':
            target = skies.sky_index
            if not 0 <= target < len(skies.skies) or not skies.skies[target].scenery:
                raise ValueError('Select a sky with a scenery tag.')
        return target, [i for i in range(len(skies.bsps)) if mask & (1 << i)]

    def invoke(self, context, _event):
        from . import zone_sets
        try:
            skies, zones, members = self.inputs(context)
            choices = [uid for uid, _, mask in members if mask]
            if not choices:
                raise ValueError('No zone set contains a BSP.')
            current = zone_sets.selected(zones)
            self.zone = current.uid if current and current.uid in choices else choices[0]
            self.original = self.reviewed(skies, members)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=480)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'zone')
        layout.prop(self, 'action', expand=True)
        try:
            skies, _, members = self.inputs(context)
            target, slots = self.assignments(skies, members)
        except ValueError as exc:
            layout.label(text=str(exc), icon='INFO')
            return
        for slot in slots:
            bsp = skies.bsps[slot]
            box = layout.box()
            box.label(text=Path(bsp.path).stem or f'BSP {slot}', icon='MESH_DATA')
            box.label(text=f'{sky_label(skies, bsp.default)} → {sky_label(skies, target)}')
            shared = [name for uid, name, mask in members if uid != self.zone and mask & (1 << slot)]
            if shared:
                for line in wrap('Also used by ' + ', '.join(shared), width=64):
                    box.label(text=line)

    def execute(self, context):
        try:
            skies, _, members = self.inputs(context)
            if hasattr(self, 'original') and self.reviewed(skies, members) != self.original:
                raise ValueError('The sky selection, defaults or zone sets changed. Review the assignments again.')
            target, slots = self.assignments(skies, members)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        changed_slots = [i for i in slots if skies.bsps[i].default != target]
        if not changed_slots:
            self.report({'INFO'}, 'These BSPs already use the selected default.')
            return {'CANCELLED'}
        for i in changed_slots:
            skies.bsps[i].default = target
        return {'FINISHED'}


class NWO_OT_InspectBuiltSkyUsage(bpy.types.Operator):
    bl_idname = 'nwo.inspect_built_sky_usage'
    bl_label = 'Inspect Built Sky Visibility'
    bl_description = 'Review which clusters use this sky in the staged visibility build'
    bl_options = {'INTERNAL'}

    def zone_items(self, context):
        return sky_zone_items(self.zone_names)

    zone_names: bpy.props.StringProperty(default='[]', options={'SKIP_SAVE', 'HIDDEN'})
    zone: bpy.props.EnumProperty(name='Zone Set', items=zone_items, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from . import save_history, zone_build, zone_sets
        from ...tags.scenario_save_history import transaction
        draft = draft_for(context.scene)
        if not draft or not draft.source:
            return {'CANCELLED'}
        path, root = Path(draft.source), Path(draft.root)
        zones = zone_sets.draft_for(context.scene)
        try:
            build = zone_build.build_for(context.scene, path)
            if not build or not zones or (zones.source, zones.tags_root) != (draft.source, draft.root):
                raise ValueError('Build visibility for this scenario first.')
            reads = save_history.floor_reads(context.scene, path)
            before = zone_sets.decode(zones.baseline) if reads else None
            with transaction(reads), read_only_tags(), \
                    ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
                groups = zone_build.builds.preview_sky(document, build, zone_sets.live_edit(context, zones, before=before),
                                                       edit_for(context, path, root), draft.sky_index)
            self.title = sky_label(draft, draft.sky_index)
            self.zone_names = json.dumps([(zone.uid, zone.name) for zone, _, _ in groups])
            self.results = {zone.uid: (matches, shared) for zone, matches, shared in groups}
            current = zone_sets.selected(zones)
            self.zone = current.uid if current and current.uid in self.results else groups[0][0].uid
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=480)

    def draw(self, _context):
        self.layout.label(text=self.title, icon='WORLD')
        self.layout.prop(self, 'zone')
        matches, shared = self.results.get(self.zone, ((), ()))
        if shared:
            for line in wrap('Saving also updates shared visibility for ' + ', '.join(shared), width=62):
                self.layout.label(text=line)
        if not matches:
            self.layout.label(text='This zone set has no attached or visible clusters for the selected sky.')
        for path, attached, visible in matches:
            box = self.layout.box()
            box.label(text=Path(path).stem, icon='MESH_DATA')
            for label, indices in (('Attached to clusters', attached), ('Visible from clusters', visible)):
                if indices:
                    for line in wrap(f'{label} · ' + ', '.join(map(str, indices)), width=62):
                        box.label(text=line)


class NWO_UL_SkyPalette(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.label(text=sky_label(data, index), icon='WORLD')


class NWO_UL_BspDefaultSkies(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row()
        row.label(text=Path(item.path).stem, icon='MESH_DATA')
        row.label(text=sky_label(data, item.default))


def editing_palette(context):
    draft = draft_for(context.scene)
    if draft and workspaces.mode(context.workspace) == 'BSP' and workspaces.editing_source(context.workspace, draft.source):
        return draft


class NWO_OT_AssignSkyFaces(bpy.types.Operator):
    bl_idname = 'nwo.assign_scenario_sky_faces'
    bl_label = 'Assign Sky to Selected Faces'
    bl_description = 'Set the source material on selected structure faces. Export and rebuild the BSP to update the level geometry'
    bl_options = {'UNDO'}

    unnumbered: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    target: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return (context.mode == 'EDIT_MESH' and editing_palette(context) is not None and
                any(ob.type == 'MESH' and ob.nwo.mesh_type == '_connected_geometry_mesh_type_structure'
                    for ob in context.objects_in_mode))

    def execute(self, context):
        import bmesh
        from ..set_sky_permutation_index import sky_material
        from ...export.export_info import FaceType

        draft = editing_palette(context)
        if draft is None or (self.target and self.target != selected_sky_token(draft)):
            self.report({'WARNING'}, 'The sky selection changed. Choose a sky in this scenario.')
            return {'CANCELLED'}
        index = -1 if self.unnumbered else draft.sky_index
        if not self.unnumbered and not (0 <= index < len(draft.skies) and draft.skies[index].scenery):
            self.report({'WARNING'}, 'Choose a sky with a scenery tag.')
            return {'CANCELLED'}
        edits = {}
        for ob in context.objects_in_mode:
            if ob.type != 'MESH' or ob.nwo.mesh_type != '_connected_geometry_mesh_type_structure':
                continue
            edits.setdefault(ob.data, []).append(ob)

        plans = []
        raw_properties = {'bungie_face_type': FaceType.sky.value, 'bungie_sky_permutation_index': max(index, 0)}
        for mesh, users in edits.items():
            bm = bmesh.from_edit_mesh(mesh)
            bm.faces.index_update()
            selected = [face.index for face in bm.faces if face.select and not face.hide]
            if not selected:
                continue
            overrides = []
            for prop, value in raw_properties.items():
                attribute = mesh.attributes.get(prop)
                if attribute is None or attribute.domain != 'FACE':
                    continue
                if attribute.data_type not in {'INT', 'INT8', 'FLOAT'}:
                    self.report({'WARNING'}, f'{mesh.name}: {prop} must be a numeric face attribute.')
                    return {'CANCELLED'}
                overrides.append((prop, value))
            plans.append((mesh, users, selected, overrides))
        if not plans:
            self.report({'INFO'}, 'Select one or more structure faces.')
            return {'CANCELLED'}
        mat = sky_material(index)
        changed = 0
        # Raw export attributes take precedence over materials. Blender only
        # exposes the full attribute API (including INT8) outside Edit Mode.
        use_polygons = any(overrides for _, _, _, overrides in plans)
        if use_polygons:
            bpy.ops.object.mode_set(mode='OBJECT')
        try:
            for mesh, users, selected, overrides in plans:
                if use_polygons:
                    faces = mesh.polygons
                else:
                    faces = bmesh.from_edit_mesh(mesh).faces
                    faces.ensure_lookup_table()
                slot = next((i for i, existing in enumerate(mesh.materials) if existing == mat
                             and all(ob.material_slots[i].link == 'DATA' for ob in users)), None)
                add_slot = slot is None
                if add_slot:
                    # A material-less mesh implicitly uses slot zero on every face.
                    if not mesh.materials and len(selected) < len(faces):
                        mesh.materials.append(None)
                    slot = len(mesh.materials)
                    mesh.materials.append(mat)
                values = [(mesh.attributes[prop].data, value) for prop, value in overrides]
                for face_index in selected:
                    face = faces[face_index]
                    if add_slot or face.material_index != slot or any(data[face_index].value != v for data, v in values):
                        changed += 1
                        face.material_index = slot
                        for data, v in values:
                            data[face_index].value = v
                if not use_polygons:
                    bmesh.update_edit_mesh(mesh, loop_triangles=False, destructive=False)
        finally:
            if use_polygons:
                bpy.ops.object.mode_set(mode='EDIT')
        if not changed:
            self.report({'INFO'}, 'No selected structure faces need this assignment.')
            return {'CANCELLED'}
        self.report({'INFO'}, f'Assigned {mat.name} to {changed} structure faces. Rebuild the BSP to preview.')
        return {'FINISHED'}


class NWO_PT_ScenarioSkies(bpy.types.Panel):
    bl_label = 'Skies'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = workspaces.INSPECTOR_TAB
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        draft = draft_for(context.scene)
        return bool(workspaces.mode(context.workspace) == 'BSP' and draft and draft.source)

    def draw(self, context):
        draft = draft_for(context.scene)
        layout = self.layout
        row = layout.row()
        row.template_list('NWO_UL_SkyPalette', '', draft, 'skies', draft, 'sky_index', rows=4)
        actions = row.column(align=True)
        add = actions.row()
        add.enabled = len(draft.skies) < tags.LIMIT
        add.operator('nwo.scenario_sky_tag', text='', icon='ADD').add = True
        actions.operator('nwo.duplicate_scenario_sky', text='', icon='DUPLICATE').target = selected_sky_token(draft)
        for direction, offset, icon in (('UP', -1, 'TRIA_UP'), ('DOWN', 1, 'TRIA_DOWN')):
            move = actions.row()
            move.enabled = (0 <= draft.sky_index + offset < len(baseline(draft.baseline).skies))
            move.operator('nwo.move_scenario_sky', text='', icon=icon).direction = direction
        undo = actions.row()
        undo.enabled = (0 <= draft.sky_index < len(draft.skies) and
                        (draft.sky_index == len(draft.skies) - 1 or draft.sky_index >= len(baseline(draft.baseline).skies)))
        undo.operator('nwo.scenario_default_sky', text='', icon='REMOVE').action = 'DISCARD'
        if draft.order:
            layout.label(text='Save applies the sky order to its BSP tags and visibility.', icon='INFO')
        if 0 <= draft.sky_index < len(draft.skies):
            sky = draft.skies[draft.sky_index]
            if sky.label or sky.object_name >= 0:
                name = layout.row(align=True)
                name.label(text=sky.label or 'Named Sky', icon='OBJECT_DATA')
                name.operator('nwo.rename_scenario_sky', text='', icon='GREASEPENCIL').target = selected_sky_token(draft)
            elif sky.scenery:
                layout.operator('nwo.rename_scenario_sky', text='Name Sky', icon='GREASEPENCIL').target = selected_sky_token(draft)
            layout.operator('nwo.scenario_sky_tag', text='Replace Sky Tag', icon='FILEBROWSER')
            if draft.sky_index < len(baseline(draft.baseline).skies):
                layout.operator('nwo.inspect_scenario_sky_usage', icon='VIEWZOOM')
            row = layout.row(align=True)
            row.operator('nwo.scenario_sky_tag', text=Path(sky.texture).stem or 'Choose Cloud Texture',
                         icon='FILEBROWSER').cloud = True
            if sky.texture:
                action = row.operator('nwo.scenario_sky_tag', text='', icon='X')
                action.cloud = action.clear = True
            for field in ('scale', 'speed', 'direction'):
                layout.prop(sky, field)
        if NWO_OT_AssignSkyFaces.poll(context):
            row = layout.row(align=True)
            assign = row.row(align=True)
            assign.enabled = 0 <= draft.sky_index < len(draft.skies) and bool(draft.skies[draft.sky_index].scenery)
            assign.operator('nwo.assign_scenario_sky_faces', text='Assign Sky to Faces').target = selected_sky_token(draft)
            row.operator('nwo.assign_scenario_sky_faces', text='Use Plain +sky').unnumbered = True
        layout.label(text='BSP Default Skies')
        layout.template_list('NWO_UL_BspDefaultSkies', '', draft, 'bsps', draft, 'bsp_index', rows=4)
        row = layout.row(align=True)
        row.enabled = 0 <= draft.bsp_index < len(draft.bsps)
        assign = row.row()
        assign.enabled = 0 <= draft.sky_index < len(draft.skies)
        assign.operator('nwo.scenario_default_sky', text='Use Selected Sky').action = 'ASSIGN'
        row.operator('nwo.scenario_default_sky', text='Clear Default').action = 'CLEAR'
        scope = layout.row()
        scope.operator_context = 'INVOKE_DEFAULT'
        scope.operator('nwo.zone_set_sky_defaults')
        from . import zone_build
        zone_build.draw(layout, context, draft, from_skies=True)
        if 0 <= draft.sky_index < len(draft.skies) and draft.source in zone_build.records(context.scene.get(zone_build.DRAFT, '{}')):
            layout.operator('nwo.inspect_built_sky_usage', icon='VIEWZOOM')
        from .ai_authoring import live_controller
        controller = live_controller(context)
        monitor = getattr(controller, 'skies', None)
        if monitor and monitor.identity == (draft.source, draft.root) and monitor.error:
            for line in wrap(monitor.error, width=46):
                layout.label(text=line)
            if monitor.error.startswith('Sky settings pending.'):
                layout.operator('nwo.retry_sky_sync', icon='FILE_REFRESH')


class Sampler:
    def __init__(self, controller):
        self.identity = str((controller.root / controller.source).resolve()), str(controller.root.resolve())
        self.original = None
        self.original_slots = None
        self.epoch = None
        self.restore()

    def restore(self):
        self.dirty, self.sent, self.error = True, None, ''
        self.due = 0.

    def order_stale(self, scene):
        draft = draft_for(scene)
        return bool(draft and (draft.source, draft.root) == self.identity
                    and self.epoch is not None and draft.order_epoch != self.epoch)

    def requires_reload(self, scene):
        from ...game.sapien_edit_status import Phase
        return self.order_stale(scene) or not self.dirty and getattr(self.error, 'phase', None) == Phase.RELOAD

    def tick(self, context):
        if not self.dirty or self.due > monotonic():
            return None
        self.dirty = False
        try:
            draft = draft_for(context.scene)
            if draft and (draft.source, draft.root) == self.identity and self.epoch is None:
                self.epoch = draft.order_epoch
            if self.order_stale(context.scene):
                self.error = 'Reload Sapien to load the saved sky order.'
                return None
            edit = edit_for(context, *self.identity, include_unchanged=True)
            if edit is None:
                if self.original is None:
                    return None
                edit = tags.Edit(self.original, self.original)
                slots = saved = self.original_slots
            else:
                saved, slots = saved_slots(draft), authored_slots(draft)
            if self.original is None:
                self.original, self.original_slots = edit.before, saved
        except (OSError, ReferenceError, RuntimeError, ValueError) as exc:
            self.sent = None
            self.error = str(exc)
            return None
        if (edit, slots, saved) != self.sent:
            self.sent = edit, slots, saved
            return edit.after, self.original, slots, self.original_slots, saved


CLASSES = (NWO_ScenarioSky, NWO_BspDefaultSky, NWO_ScenarioSkies, NWO_OT_ChooseScenarioSkyTag, NWO_OT_DuplicateScenarioSky, NWO_OT_RenameScenarioSky,
           NWO_OT_EditScenarioDefaultSky, NWO_OT_MoveScenarioSky, NWO_OT_ZoneSetSkyDefaults, NWO_OT_RetrySkySync, NWO_OT_InspectScenarioSkyUsage, NWO_OT_InspectBuiltSkyUsage,
           NWO_UL_SkyPalette, NWO_UL_BspDefaultSkies, NWO_OT_AssignSkyFaces,
           NWO_PT_ScenarioSkies)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.nwo_scenario_skies = bpy.props.PointerProperty(type=NWO_ScenarioSkies)


def unregister():
    global _legacy
    _legacy = None
    del bpy.types.Scene.nwo_scenario_skies
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    baseline.cache_clear()
