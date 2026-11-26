"""Capture Blender object selections and retain their exact game instances."""
from dataclasses import dataclass
from pathlib import Path
import bpy

from ..game import object_transform, reach_model
from ..scenario_object_identity import ObjectIdentifier

_targets = {}
_tokens = {}


class NWO_HaloScriptTargetBinding(bpy.types.PropertyGroup):
    token: bpy.props.StringProperty(options={'SKIP_SAVE'})
    screen: bpy.props.StringProperty(options={'SKIP_SAVE'})


@dataclass(eq=False)
class Target:
    session: object
    tag: str
    context: tuple
    connections: int
    label: str
    name: str = ''
    identifier: object = None
    source: str = ''
    resolved: object = None
    dropped: bool = False
    expression: str = ''
    invalid: bool = False

    def check(self):
        info = self.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            raise ConnectionError('The object’s game connection changed. Select the object again')
        if self.session.process.model_context() != self.context:
            raise ValueError('The game map changed. Select the object again')

    def resolve(self, client, deadline):
        """Resolve once, then validate the same salted handle on every edit."""
        if self.invalid:
            raise ValueError('This object binding expired. Select the object again')
        try:
            return self._resolve(client, deadline)
        except Exception:
            self.invalid = True
            raise

    def _resolve(self, client, deadline):
        self.check()
        session = self.session
        if self.dropped:
            reach_model.validate_target(session, client, deadline, self.resolved, check_health=False)
            return self.resolved
        if self.resolved is None and self.expression:
            result = reach_model._request(client, deadline, f'(list_get {self.expression} 0)')
            handle = result.raw_value if result.type_id > 11 else None
            if type(handle) is not int or not 0 <= handle < 0xffffffff:
                raise ValueError('The animation target is not present in the game')
            self.resolved = reach_model.DroppedObject(self.tag, (0, handle), self.context, self.connections)
        if self.resolved is None:
            catalog = object_transform.placements(Path(session.project_path) / 'tags', self.context[0],
                session.protocol.game, include_unnamed=True)
            if self.identifier is not None:
                entries = [entry for rows in catalog.values() for entry in rows
                           if entry.identifier is not None and entry.identifier.key == self.identifier.key
                           and object_transform.key(entry.scenario) == object_transform.key(self.source)]
            else:
                entries = catalog.get(self.name.casefold(), ())
            if len(entries) != 1 or object_transform.key(entries[0].definition) != object_transform.key(self.tag):
                raise ValueError('The selected scenario object is missing or ambiguous. Refresh scenario objects')
            entry = entries[0]
            game = session.protocol.game
            if entry.identifier is not None:
                if game == 'halo1':
                    from ..game.halo1_object_sync import object_by_identifier
                    found = object_by_identifier(session, client, deadline, entry, self.context)
                elif game == 'reach':
                    from ..mantini.mantini_spatial_native import object_by_identifier
                    found = object_by_identifier(session, client, deadline, entry.identifier)
                else:
                    from ..game.dropped_object_pose import object_by_identifier
                    found = object_by_identifier(session, client, deadline, entry.identifier, self.context)
                if found is None:
                    raise ValueError('The selected scenario object is not present in the game')
                handle, definition = found
            else:
                result = reach_model._request(client, deadline, f'(list_get {reach_model.quote(entry.name)} 0)')
                handle, definition = result.raw_value, 0
            if not 0 <= handle < 0xffffffff:
                raise ValueError('The selected object is not present in the game')
            self.resolved = reach_model.DroppedObject(self.tag, (definition, handle), self.context, self.connections)
        target = self.resolved
        if session.protocol.game == 'reach':
            from ..game import reach_object_batch as batch
            row, = batch.exchange(session, client, deadline,
                [batch.Request(target.entry[1], target.entry[0] or batch.NONE)], self.context)
            if row.status not in {batch.OK, batch.ATTACHED, batch.INVALID_POSE}:
                raise ValueError(batch.ERRORS.get(row.status, 'The selected game object is unavailable'))
            definition = row.tag
        elif session.protocol.game == 'halo1':
            from ..game.halo1_object_sync import inspect
            definition = inspect(session, client, deadline, target).entry[0]
        else:
            from ..game.dropped_object_pose import inspect
            definition = inspect(session, client, deadline, target.entry[1], self.context)
        actual = session.process.dropped_tag_name(definition)
        if self.tag and object_transform.key(actual) != object_transform.key(Path(self.tag).with_suffix('')):
            raise ValueError('The selected runtime object no longer matches its tag')
        if target.entry[0] and target.entry[0] != definition:
            raise ValueError('The selected runtime object was replaced')
        self.check()
        self.resolved = reach_model.DroppedObject(self.tag, (definition, target.entry[1]), self.context, self.connections)
        return self.resolved


def selected(context, session):
    from .. import utils
    from . import game_view, game_view_runtime, haloscript_dropped
    from .haloscript_transform import SCENARIO_OBJECT

    if session is None:
        raise ConnectionError('Select a connected game tool first')
    info = session.info()
    if info.state != 'connected':
        raise ConnectionError('Connect to a game tool first')
    try:
        map_context = session.process.model_context()
    except RuntimeError as exc:
        raise ValueError('Load a scenario in the selected tool first') from exc
    marker = context.view_layer.objects.active
    if marker is not None and not marker.select_get():
        raise ValueError('Select a scenario object, linked drop or tracked runtime object')
    while marker is not None:
        for link in haloscript_dropped._links:
            if link.marker == marker and link.scene == context.scene and link.stream.session is session:
                link.stream.check()
                return _retain(marker, Target(session, link.stream.target.tag, map_context, info.connections,
                    marker.name, resolved=link.stream.target))
        tracker = game_view_runtime._tracker
        if tracker is not None and tracker.session is session and tracker.scene == context.scene:
            for (handle, definition), tracked in tracker.markers.items():
                if tracked == marker:
                    if tracker.binding != (info.connections, map_context):
                        raise ValueError('This runtime marker belongs to an earlier game map')
                    tag = marker.nwo.marker_game_instance_tag_name
                    target = reach_model.DroppedObject(tag, (definition, handle), map_context, info.connections)
                    return _retain(marker, Target(session, tag, map_context, info.connections,
                        marker.name, resolved=target))
        props = getattr(marker, 'nwo', None)
        if props is not None and props.marker_type == SCENARIO_OBJECT:
            tag = utils.relative_path(props.marker_game_instance_tag_name.strip())
            if not tag or tag.lower().endswith('.prefab'):
                raise ValueError('Select a scenario object with an object tag')
            target = Target(session, tag, map_context, info.connections, marker.name,
                name=marker.name, identifier=ObjectIdentifier.decode(props.scenario_object_identifier),
                source=props.scenario_object_source_scenario)
            if not target.source:
                target.identifier = None
            view = game_view._live
            if (view is not None and view.session is session and view.scene == context.scene
                    and view.edits is not None and view.connections == info.connections and view.map == map_context):
                binding = view.edits.bindings.get(marker.session_uid)
                if binding is not None and not binding.recovering and not binding.blocked and binding.handle != 0xffffffff:
                    target.resolved = reach_model.DroppedObject(tag, (0, binding.handle), map_context, info.connections)
            if target.identifier is None and target.resolved is None and not props.scenario_object_unique_name:
                raise ValueError('Refresh this scenario object to restore its game identity')
            return _retain(marker, target)
        marker = marker.parent
    raise ValueError('Select a scenario object, linked drop or tracked runtime object')


def dropped(session):
    target = getattr(session, 'model_target', None)
    if target is None:
        raise ValueError('Drop an object in the selected tool first')
    return _retain(None, Target(session, target.tag, target.context, session.info().connections,
        Path(target.tag).name, resolved=target, dropped=True))


def expression(session, value, label):
    if not value.strip():
        raise ValueError('Enter an animation object expression')
    return _retain(None, Target(session, '', session.process.model_context(), session.info().connections,
        label, expression=value))


def _retain(marker, target):
    identity = (target.session, target.connections, target.context,
        marker.session_uid if marker is not None else id(target.resolved), target.tag, target.name,
        target.identifier, target.source, target.resolved.entry if target.resolved is not None else None, target.expression)
    retained = _targets.get(identity)
    if retained is None or retained.invalid:
        retained = _targets[identity] = target
    return retained


def bind(layout, target, *, screen=''):
    token = str(id(target))
    _tokens[token] = target
    records = bpy.context.window_manager.nwo_haloscript_target_bindings
    key = token + ':' + screen
    record = records.get(key)
    if record is None:
        record = records.add()
        record.name, record.token, record.screen = key, token, screen
    layout.context_pointer_set('haloscript_object_binding', record)


def editing(context):
    record = getattr(context, 'haloscript_object_binding', None)
    target = _tokens.get(record.token) if record is not None else None
    if target is None:
        raise ValueError('Choose an animation target before editing')
    return target


def clear():
    _targets.clear()
    _tokens.clear()
    if hasattr(bpy.context.window_manager, 'nwo_haloscript_target_bindings'):
        bpy.context.window_manager.nwo_haloscript_target_bindings.clear()


property_classes = (NWO_HaloScriptTargetBinding,)


def register():
    bpy.types.WindowManager.nwo_haloscript_target_bindings = bpy.props.CollectionProperty(
        type=NWO_HaloScriptTargetBinding, options={'SKIP_SAVE'})


def unregister():
    clear()
    del bpy.types.WindowManager.nwo_haloscript_target_bindings
