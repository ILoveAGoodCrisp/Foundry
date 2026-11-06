"""Promote live previews, then rebind them to exported scenario placements."""
from dataclasses import dataclass
from pathlib import Path
import time

import bpy

from .. import utils
from ..game import object_transform
from ..game.game_view_editing import target_key
from ..game.scenario_sync_state import Reconnect, RETRY_INTERVAL

records = []
KEPT = 'live_drop_kept'


@dataclass(eq=False)
class KeptDrop:
    link: object
    reconnect: object
    value: object = None  # Published only after a successful tag transaction.
    export_token: object = None
    resolver: object = None
    future: object = None
    retry_at: float = 0
    error: str = ''

    def close(self):
        if self.resolver is not None: self.resolver.close()
        self.resolver = self.future = None


def kept(marker):
    from .haloscript_transform import SCENARIO_OBJECT
    return (marker.nwo.get(KEPT, False) and marker.nwo.marker_type == SCENARIO_OBJECT
            and marker.nwo.export_this)


def owns(marker):
    return any(item.link.marker == marker and kept(marker) for item in records)


def clear(session=None):
    for item in tuple(records):
        if session is None or item.link.stream.session is session:
            item.close()
            records.remove(item)


def keep(context, link):
    from . import haloscript_transform as transforms
    from ..tags.scenario_objects import object_types, object_fields, authoring_property
    marker, session = link.marker, link.stream.session
    link.sample()  # Reject expired drops before changing any authoring settings.
    if owns(marker): raise ValueError('This drop is already a scenario object')
    game = session.protocol.game
    settings = utils.get_scene_props()
    if settings.asset_type != 'scenario':
        raise ValueError('Open a scenario asset before keeping a dropped object')
    if game != utils.get_game() or Path(session.project_path, 'tags').resolve() != Path(utils.get_tags_path()).resolve():
        raise ValueError('Select the same project in Blender and TagTest')
    scenario = utils.get_asset_tag('.scenario', True)
    key = lambda p: object_transform.key(p).removesuffix('.scenario')
    if scenario and Path(scenario).is_absolute():
        try: scenario = Path(scenario).resolve().relative_to(Path(utils.get_tags_path()).resolve()).as_posix()
        except ValueError: scenario = ''
    if not scenario or key(scenario) != key(link.stream.target.context[0]):
        raise ValueError('Open the scenario asset currently loaded in TagTest')
    block = next((block for block, _, extension, _ in object_types(game)
                  if Path(link.stream.target.tag).suffix.casefold() == '.' + extension), None)
    if block is None: raise ValueError('This object type cannot be saved as a scenario placement in this game')
    # Scenario placements store a variant, not arbitrary region overrides.
    if link.permutations:
        raise ValueError('Choose a named variant before keeping this drop; scenario placements cannot save region permutation overrides')
    matrix = marker.evaluated_get(context.evaluated_depsgraph_get()).matrix_world.copy()
    _, _, scale = transforms.matrix_transform(matrix)
    if game == 'halo1' and abs(scale - 1) > .0001:
        raise ValueError('Halo 1 scenario placements cannot save scale; set the linked marker scale to 1 first')
    fields = object_fields(game, block)
    variant_field = next((field for field in fields if field.path[-1] == 'variant name'), None)
    if link.variant and variant_field is None:
        raise ValueError('This game cannot save a variant on this scenario placement')
    enable_authoring = True
    if not getattr(settings, authoring_property(block)):
        from ..tags.backend import read_only_tags
        from ..tags.scenario import ScenarioDocument
        with read_only_tags(), ScenarioDocument(scenario, tags_root=utils.get_tags_path(), game=game, must_exist=True) as doc:
            enable_authoring = not len(doc.block(doc.tag.root(), block))
    # Preserve a safe name fallback for games without authored-ID lookup.
    unique = game not in object_transform.UID_GAMES
    name = marker.name.removesuffix(' (Live)')
    if unique:
        name = ''.join(c if c.isascii() and (c.isalnum() or c == '_') else '_' for c in name)[:26] or 'object'
        names = {ob.name.casefold() for ob in bpy.data.objects if ob != marker}
        base, number = name, 1
        while name.casefold() in names:
            name = base[:24] + '_' + str(number)
            number += 1
        object_transform.reach_model.quote(name)
    marker.name = name
    nwo = marker.nwo
    nwo.marker_type = transforms.SCENARIO_OBJECT
    nwo.scenario_object_type = block
    nwo.scenario_object_unique_name = unique
    nwo.scenario_object_identifier = nwo.scenario_object_source_scenario = ''
    nwo.scenario_child_scenario = ''
    nwo['scenario_object_native_axes'] = True
    if variant_field is not None: setattr(nwo, variant_field.property_name(), link.variant)
    nwo.export_this = True
    nwo[KEPT] = True
    # Enabling a populated category would replace placements the user may not
    # have imported. Keep that existing authoring choice explicit.
    if enable_authoring: setattr(settings, authoring_property(block), True)
    records.append(KeptDrop(link, Reconnect(link.stream.target.context, link.stream.target.connections),
        error=('Export scenario objects, then reload the map' if enable_authoring else
               f'Import existing {block} placements and enable scenario authoring before exporting')))
    return marker


def exported(objects):
    """Accept identities only after all scenario files have been saved."""
    from . import haloscript_transform as transforms
    for item in records:
        marker = item.link.marker
        if not includes(objects, marker) or not kept(marker): continue
        item.close()
        try:
            with bpy.context.temp_override(scene=item.link.scene, view_layer=item.link.view_layer):
                item.value = transforms.sample(bpy.context, ob=marker, selected_only=False, include_dropped=True)
            session = item.link.stream.session
            item.export_token = session.process.model_context(), session.info().connections
            item.error = 'Saved placement; reload the map to reconnect'
        except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
            item.value = item.export_token = None
            item.error = str(exc)


def validate_export(objects):
    """Reject live-only state that the destination placement cannot represent."""
    from . import haloscript_transform as transforms
    for item in records:
        link = item.link
        if not includes(objects, link.marker) or not kept(link.marker): continue
        if link.permutations:
            raise ValueError(f'{link.marker.name}: choose a named variant before exporting; scenario placements cannot save region permutation overrides')
        if object_transform.key(link.marker.nwo.marker_game_instance_tag_name) != object_transform.key(link.stream.target.tag):
            raise ValueError(f'{link.marker.name}: stop linked marker sync before changing its object tag')
        _, _, scale = transforms.matrix_transform(link.marker.matrix_world)
        if link.stream.session.protocol.game == 'halo1' and abs(scale - 1) > .0001:
            raise ValueError(f'{link.marker.name}: Halo 1 scenario placements cannot save scale; set the marker scale to 1 first')


def includes(objects, marker):
    # The export pipeline supplies evaluated placement records, not bpy objects.
    return any(ob.nwo.as_pointer() == marker.nwo.as_pointer() for ob in objects)


def appearance_changed(link):
    if not owns(link.marker): return
    from ..tags.scenario_objects import object_fields
    for field in object_fields(link.stream.session.protocol.game, link.marker.nwo.scenario_object_type):
        if field.path[-1] == 'variant name':
            setattr(link.marker.nwo, field.property_name(), link.variant)


def tick(context, links, *, blocked):
    from . import haloscript_dropped as drops, haloscript_transform as transforms
    counts = {}
    for item in tuple(records):
        link = item.link
        try:
            if not link.marker.as_pointer() or link.scene.objects.get(link.marker.name) != link.marker:
                item.close()
                records.remove(item)
                continue
            if not kept(link.marker):
                item.close()
                item.value = item.export_token = None
                continue  # Undoing promotion restores an ordinary live preview.
            with context.temp_override(scene=link.scene, view_layer=link.view_layer):
                if object_transform.key(link.marker.nwo.marker_game_instance_tag_name) != object_transform.key(link.stream.target.tag):
                    raise ValueError('Stop linked marker sync before changing its object tag')
                if item.value is not None:
                    current = transforms.sample(context, ob=link.marker, selected_only=False, include_dropped=True)
                    layer = link.scene.session_uid, link.view_layer.name
                    if layer not in counts: counts[layer] = transforms.identity_counts(context)
                    if target_key(current) != target_key(item.value) or counts[layer].get(target_key(current)[:-1]) != 1:
                        raise ValueError('The kept placement identity changed or is duplicated; export it again')
                if link in links: continue
                if item.value is None:
                    item.error = 'Export scenario objects, then reload the map'
                    continue
                session = link.stream.session
                token = item.reconnect.poll(session)
                if token is None:
                    item.error = item.reconnect.waiting
                    item.close()
                    continue
                if token == item.export_token:
                    item.error = 'Reload the map to use the saved placement'
                    continue
                if drops.CoordinateSystem.from_scene(utils.get_scene_props()) != link.convention:
                    raise ValueError('Scene units or forward axis changed; restart sync')
                if item.future is not None:
                    item.resolver.check()
                    if not item.future.done(): continue
                    result = item.future.result()
                    item.close()
                    if not isinstance(result, drops.sync.DropResult): raise ValueError(str(result))
                    current_matrix = link.marker.evaluated_get(link.view_layer.depsgraph).matrix_world.copy()
                    dirty = link.force_write or not drops.same_matrix(current_matrix, link.baseline)
                    if not dirty:
                        link.marker.matrix_world = drops.pose_matrix(result.pose, link.convention)
                        link.view_layer.update()
                        current_matrix = link.marker.matrix_world.copy()
                    link.stream = drops.sync.Sync(session, result.target)
                    link.baseline = current_matrix.copy()
                    link.observed = current_matrix.copy()
                    link.force_write, link.future, link.error = dirty, None, ''
                    link.pending_wake = link.waking = link.writing = False
                    links.append(link)
                    item.reconnect.accept(token)
                    item.error = ''
                elif time.monotonic() >= item.retry_at and not blocked(session.pid) and not drops.transforming(link.scene):
                    item.retry_at = time.monotonic() + RETRY_INTERVAL
                    item.resolver = object_transform.Sync(session, scenario=item.reconnect.scenario)
                    item.future = item.resolver.resolve(current)
        except (ValueError, RuntimeError, OSError, ReferenceError) as exc:
            item.close()
            if link in links:
                link.stream.close()
                links.remove(link)
            item.error = str(exc)
            item.retry_at = time.monotonic() + RETRY_INTERVAL


def draw(layout, context, session=None):
    from . import haloscript_dropped as drops
    marker = context.view_layer.objects.active
    link = next((link for link in drops._links if link.marker == marker
                 and (session is None or link.stream.session is session)), None)
    if link is not None and not kept(marker):
        layout.operator('nwo.keep_dropped_scenario_object', icon='PINNED')
    for item in records:
        if (item.link.marker == marker and (session is None or item.link.stream.session is session)
                and kept(marker) and item.error):
            layout.label(text=item.error, icon='INFO')


class NWO_OT_KeepDroppedScenarioObject(bpy.types.Operator):
    bl_idname = 'nwo.keep_dropped_scenario_object'
    bl_label = 'Keep as Scenario Object'
    bl_description = 'Make this linked drop an exportable scenario placement; export scenario objects and reload the map to save it in game'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        from . import haloscript_dropped as drops
        marker = context.view_layer.objects.active
        return marker is not None and not kept(marker) and any(link.marker == marker for link in drops._links)

    def execute(self, context):
        from . import haloscript_dropped as drops
        link = next((link for link in drops._links if link.marker == context.view_layer.objects.active), None)
        try:
            if link is None: raise ValueError('Select a linked dropped marker')
            keep(context, link)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, 'Kept scenario object; export scenario objects and reload the map')
        return {'FINISHED'}


operator_classes = (NWO_OT_KeepDroppedScenarioObject,)
