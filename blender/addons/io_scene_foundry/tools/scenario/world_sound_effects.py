"""Author scenario-local Reach sound effects and audition the loaded collection."""
from base64 import b64encode
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import bpy

from ...game.reach_model import quote
from ...tags import scenario_sound_effects as sound
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ..haloscript import _HaloScriptOperation, _busy
from .world_interpolators import controller_for
from . import ai_frame_preview, environment_profiles as presets


KIND = 'sound_effects'
EFFECT_FLAGS = (('turn off in splitscreen', 'Disable in Split Screen', ''),
                ('only turn on in first person', 'First Person Only', ''))
COMPONENT_FLAGS = (("don't play at start", 'Skip Start', ''), ('play on stop', 'Play on Stop', ''),
                   ('play alternate', 'Alternate', ''), ('sync with origin looping sound', 'Sync to Source Loop', ''))
EFFECT_ACTIONS = (('EDIT', 'Edit Effect', ''), ('ADD', 'Add Effect', ''), ('DUPLICATE', 'Duplicate Effect', ''),
                  ('REMOVE', 'Remove Effect', ''), ('UP', 'Move Up', ''), ('DOWN', 'Move Down', ''))
COMPONENT_ACTIONS = (('ADD', 'Add Component', ''), ('DUPLICATE', 'Duplicate Component', ''),
                     ('REMOVE', 'Remove Component', ''), ('UP', 'Move Up', ''), ('DOWN', 'Move Down', ''))


def stamp_owner(owner):
    return sha256(repr(owner).encode()).hexdigest()


def stamp_bank(owner, edit):
    return stamp_owner((owner, edit.source, edit.stamp))


def definition(context):
    from .spawn_settings import draft_for
    from .world_references import REFERENCE_FIELDS

    draft = draft_for(context.scene)
    if not draft or not draft.source:
        raise ValueError('Load World Settings first.')
    owner, edit, _ = presets.open_preset(context, KIND)
    with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
        tag, _ = presets.tags.project(document, REFERENCE_FIELDS[KIND], edit)
        effects = sound.tag_effects(document, tag)
    return owner, edit, tag, effects


class NWO_SoundEffectChoice(bpy.types.PropertyGroup):
    pass


class NWO_SoundEffectComponent(bpy.types.PropertyGroup):
    source_slot: bpy.props.IntProperty(default=-1)
    source: bpy.props.StringProperty(name='Sound Tag', subtype='FILE_PATH')
    gain: bpy.props.FloatProperty(name='Gain (dB)', precision=3)
    flags: bpy.props.EnumProperty(name='Playback', items=COMPONENT_FLAGS, options={'ENUM_FLAG'})


class NWO_SoundEffectFields(bpy.types.PropertyGroup):
    effect_name: bpy.props.StringProperty(name='Name')
    flags: bpy.props.EnumProperty(name='Playback', items=EFFECT_FLAGS, options={'ENUM_FLAG'})
    radio: bpy.props.StringProperty(name='Radio Settings', subtype='FILE_PATH')
    lowpass: bpy.props.BoolProperty(name='Low-Pass Filter')
    attack: bpy.props.FloatProperty(name='Attack (s)', min=0., precision=4)
    release: bpy.props.FloatProperty(name='Release (s)', min=0., precision=4)
    cutoff: bpy.props.FloatProperty(name='Cutoff (Hz)', min=0., default=18000.)
    gain: bpy.props.FloatProperty(name='Filter Gain (dB)', precision=3)
    components: bpy.props.CollectionProperty(type=NWO_SoundEffectComponent)
    component_index: bpy.props.IntProperty(default=0)


class NWO_UL_SoundEffectComponents(bpy.types.UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_property, index):
        layout.label(text=Path(item.source.replace('\\', '/')).stem or f'Component {index + 1}', icon='SOUND')
        layout.label(text=f'{item.gain:g} dB')


class NWO_OT_ChangeSoundEffectComponent(bpy.types.Operator):
    bl_idname = 'nwo.change_sound_effect_component'
    bl_label = 'Change Sound Component'
    bl_options = {'INTERNAL'}
    action: bpy.props.EnumProperty(items=COMPONENT_ACTIONS)

    @classmethod
    def description(cls, _context, props):
        return next(label for action, label, _ in COMPONENT_ACTIONS if action == props.action)

    def execute(self, context):
        settings = getattr(context, 'sound_effect_fields', None)
        if settings is None:
            return {'CANCELLED'}
        rows, index = settings.components, settings.component_index
        if self.action in ('ADD', 'DUPLICATE') and len(rows) == sound.MAX_COMPONENTS:
            self.report({'WARNING'}, 'This effect already contains 16 sound components.')
            return {'CANCELLED'}
        if self.action == 'ADD':
            rows.add()
            settings.component_index = len(rows) - 1
        elif not 0 <= index < len(rows):
            return {'CANCELLED'}
        elif self.action == 'DUPLICATE':
            original = rows[index]
            duplicate = rows.add()
            duplicate.source_slot, duplicate.source = original.source_slot, original.source
            duplicate.gain, duplicate.flags = original.gain, original.flags
            rows.move(len(rows) - 1, index + 1)
            settings.component_index = index + 1
        elif self.action == 'REMOVE':
            rows.remove(index)
            settings.component_index = max(0, min(index, len(rows) - 1))
        else:
            destination = index - 1 if self.action == 'UP' else index + 1
            if not 0 <= destination < len(rows):
                return {'CANCELLED'}
            rows.move(index, destination)
            settings.component_index = destination
        return {'FINISHED'}


def tag_path(value, root):
    path = Path(bpy.path.abspath(value) if value.startswith('//') else value)
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError as exc:
            raise ValueError('Choose a tag inside this project’s tags folder.') from exc
    return path.as_posix() if value else ''


def apply_settings(document, row, settings):
    name = presets.tags.entry_name(settings.effect_name)
    row.field('name').set(name)
    playback = row.field('playback').as_struct()
    sound.set_flags(playback, settings.flags, (flag[0] for flag in EFFECT_FLAGS))
    sound.set_reference(document, playback, 'radio effect', tag_path(settings.radio, document.tags_root), sound.RADIO)
    filters = playback.field('lowpass effect').as_block()
    if settings.lowpass:
        filter_row = filters[0 if len(filters) else filters.add()]
        filter_row.field('attack').set(presets.tags.scalar(settings.attack))
        filter_row.field('release').set(presets.tags.scalar(settings.release))
        data = filter_row.field('settings').as_struct()
        data.field('cutoff frequency').set(presets.tags.scalar(settings.cutoff))
        data.field('output gain').set(presets.tags.scalar(settings.gain))
    else:
        filters.clear()
    components = playback.field('sound components').as_block()
    originals = [components.snapshot(i) for i in range(len(components))]
    components.clear()
    for component in settings.components:
        slot = component.source_slot
        if slot < -1 or slot >= len(originals):
            raise ValueError('A source component changed. Reopen the effect.')
        sub = components[components.add() if slot == -1 else components.paste(len(components), originals[slot])]
        sound.set_reference(document, sub, 'sound', tag_path(component.source, document.tags_root), sound.COMPONENT)
        sub.field('gain').set(presets.tags.scalar(component.gain))
        sound.set_flags(sub, component.flags, (flag[0] for flag in COMPONENT_FLAGS))


class NWO_OT_EditScenarioSoundEffect(bpy.types.Operator):
    bl_idname = 'nwo.edit_scenario_sound_effect'
    bl_label = 'Edit Sound Effect'
    bl_options = {'UNDO', 'INTERNAL'}
    slot: bpy.props.IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    guard: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    action: bpy.props.EnumProperty(items=EFFECT_ACTIONS, options={'SKIP_SAVE'})
    settings: bpy.props.PointerProperty(type=NWO_SoundEffectFields, options={'SKIP_SAVE'})

    @classmethod
    def description(cls, _context, props):
        return next(label for action, label, _ in EFFECT_ACTIONS if action == props.action)

    def invoke(self, context, event):
        if self.action == 'REMOVE':
            return context.window_manager.invoke_confirm(self, event)
        if self.action not in ('ADD', 'EDIT'):
            return self.execute(context)
        try:
            from .script_points import unique_name

            owner, edit, _tag, effects = definition(context)
            guard = stamp_bank(owner, edit)
            if self.guard and self.guard != guard:
                raise ValueError('The sound collection changed. Reopen Sound Effects.')
            self.guard = guard
            settings = self.settings
            settings.components.clear()
            if self.action == 'ADD':
                settings.effect_name = unique_name('sound_effect', (effect.name for effect in effects))
            else:
                if not 0 <= self.slot < len(effects):
                    raise ValueError('Select a sound effect.')
                effect = effects[self.slot]
                settings.effect_name = '' if effect.name == '<empty>' else effect.name
                settings.flags = set(effect.flags) & {flag[0] for flag in EFFECT_FLAGS}
                settings.radio = effect.radio
                settings.lowpass = bool(effect.lowpass)
                if effect.lowpass:
                    settings.attack, settings.release, settings.cutoff, settings.gain = effect.lowpass[0]
                for index, (path, gain, flags) in enumerate(effect.components):
                    row = settings.components.add()
                    row.source_slot, row.source, row.gain = index, path, gain
                    row.flags = set(flags) & {flag[0] for flag in COMPONENT_FLAGS}
            self.ready = True
            return context.window_manager.invoke_props_dialog(self, width=570, confirm_text='Stage Effect')
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def draw(self, _context):
        settings = self.settings
        layout = self.layout
        for field in ('effect_name', 'flags', 'radio'):
            layout.prop(settings, field)
        box = layout.box()
        box.prop(settings, 'lowpass')
        if settings.lowpass:
            for field in ('cutoff', 'gain', 'attack', 'release'):
                box.prop(settings, field)
        row = layout.row()
        row.template_list('NWO_UL_SoundEffectComponents', '', settings, 'components', settings, 'component_index', rows=3)
        buttons = row.column(align=True)
        buttons.context_pointer_set('sound_effect_fields', settings)
        for action, icon in (('ADD', 'ADD'), ('DUPLICATE', 'DUPLICATE'), ('REMOVE', 'REMOVE'),
                             ('UP', 'TRIA_UP'), ('DOWN', 'TRIA_DOWN')):
            buttons.operator('nwo.change_sound_effect_component', text='', icon=icon).action = action
        if 0 <= settings.component_index < len(settings.components):
            component = settings.components[settings.component_index]
            for field in ('source', 'gain', 'flags'):
                layout.prop(component, field)

    def execute(self, context):
        from .script_points import unique_name

        try:
            owner, edit, tag, effects = definition(context)
            if self.guard and self.guard != stamp_bank(owner, edit):
                raise ValueError('The sound collection changed. Reopen Sound Effects.')
            rows = sound.rows(tag)
            if self.action != 'ADD' and not 0 <= self.slot < len(rows):
                raise ValueError('Select a sound effect.')
            if self.action in ('ADD', 'DUPLICATE') and len(rows) >= sound.MAX_EFFECTS:
                raise ValueError('Reach supports up to 128 effects in a collection.')
            if self.action in ('ADD', 'EDIT'):
                if not getattr(self, 'ready', False):
                    raise ValueError('Open the editor to set the effect’s playback options.')
                index = rows.add() if self.action == 'ADD' else self.slot
                _, source, root, *_ = owner
                with ai_frame_preview.frame_document(context.scene, Path(source), Path(root)) as document:
                    apply_settings(document, rows[index], self.settings)
            elif self.action == 'DUPLICATE':
                name = effects[self.slot].name
                name = unique_name((name if name and name != '<empty>' else 'sound_effect') + '_copy',
                                   (effect.name for effect in effects))
                index = rows.paste(self.slot + 1, rows.snapshot(self.slot))
                rows[index].field('name').set(name)
            elif self.action == 'REMOVE':
                rows.delete(self.slot)
            else:
                destination = self.slot - 1 if self.action == 'UP' else self.slot + 1
                if not 0 <= destination < len(rows):
                    return {'CANCELLED'}
                rows.swap(self.slot, destination)
            payload = b64encode(tag.write_to_bytes()).decode('ascii')
            presets.stage_preset(context, owner, replace(edit, payload=payload), ())
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_OT_BrowseScenarioSoundEffects(bpy.types.Operator):
    bl_idname = 'nwo.browse_scenario_sound_effects'
    bl_label = 'Browse Sound Effects'
    bl_description = 'Edit the sound effect collection and audition a loaded effect in Sapien'
    bl_options = {'INTERNAL'}

    entries: bpy.props.CollectionProperty(type=NWO_SoundEffectChoice, options={'SKIP_SAVE'})
    entry: bpy.props.StringProperty(name='Effect', options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        try:
            if not draft or not draft.source:
                raise ValueError('Load World Settings to browse sound effects.')
            owner, edit, _tag, self.effects = definition(context)
            self.owner = stamp_owner(owner)
            self.guard = stamp_bank(owner, edit)
            self.path = edit.source
            self.pending = bool(edit.payload)
            self.stamp = sound.stamp(draft.root, self.path)
            self.names = Counter(effect.name.casefold() for effect in self.effects)
            self.entries.clear()
            for index, effect in enumerate(self.effects):
                name = effect.name if effect.name and effect.name != '<empty>' else 'Unnamed effect'
                self.entries.add().name = f'{index + 1} · {name}'
            self.entry = self.entries[0].name if self.entries else ''
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=520)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or self.owner != stamp_owner(presets.identity(context, draft, KIND)):
            self.layout.label(text='The sound effect collection changed. Reopen the browser.')
            return
        self.layout.label(text=self.path, icon='SOUND')
        if self.pending:
            self.layout.label(text='Pending scenario-local copy', icon='FILE')
        elif not draft.sound_effects:
            self.layout.label(text='Inherited from project globals')
        op = self.layout.operator('nwo.edit_scenario_sound_effect', text='Add Effect', icon='ADD')
        op.action, op.guard = 'ADD', self.guard
        if not self.effects:
            self.layout.label(text='This collection contains no effects.')
            return
        self.layout.prop_search(self, 'entry', self, 'entries')
        index = self.entries.find(self.entry)
        if index < 0:
            return
        row = self.layout.row(align=True)
        for action, icon, enabled in (('EDIT', 'GREASEPENCIL', True), ('DUPLICATE', 'DUPLICATE', True),
                                      ('UP', 'TRIA_UP', index > 0), ('DOWN', 'TRIA_DOWN', index + 1 < len(self.effects)),
                                      ('REMOVE', 'TRASH', True)):
            button = row.row(align=True)
            button.enabled = enabled
            op = button.operator('nwo.edit_scenario_sound_effect', text='Edit Effect' if action == 'EDIT' else '', icon=icon)
            op.action, op.slot, op.guard = action, index, self.guard
        effect = self.effects[index]
        if effect.flags:
            self.layout.label(text=', '.join(effect.flags))
        if effect.radio:
            self.layout.label(text=f'Radio effect · {effect.radio}')
        for attack, release, cutoff, gain in effect.lowpass:
            self.layout.label(text=f'Low-pass · {cutoff:g} Hz · {gain:g} dB')
            self.layout.label(text=f'Attack {attack:g} s · Release {release:g} s')
        for path, gain, flags in effect.components:
            self.layout.label(text=f'{Path(path).name or "Unassigned sound"} · {gain:g} dB')
            if flags:
                self.layout.label(text=', '.join(flags))
        if not (effect.radio or effect.lowpass or effect.components):
            self.layout.label(text='This entry has no playback effects.')
            return
        controller = controller_for(context, draft)
        if controller and not self.pending and controller.state.get('sound_effect_reference') == (self.path, self.stamp):
            if effect.name and effect.name != '<empty>' and self.names[effect.name.casefold()] == 1:
                op = self.layout.operator('nwo.preview_scenario_sound_effect', text='Preview for 1 Second', icon='PLAY')
                op.effect, op.path, op.source = effect.name, self.path, draft.source
                op.connection, op.stamp = str(controller.session.pid), repr(self.stamp)
        elif controller:
            self.layout.label(text='Save and reload Sapien to preview this collection.', icon='INFO')


class NWO_OT_PreviewScenarioSoundEffect(_HaloScriptOperation, bpy.types.Operator):
    bl_idname = 'nwo.preview_scenario_sound_effect'
    bl_label = 'Preview Sound Effect'
    bl_description = 'Ask Sapien to play the selected effect for one second at full strength'
    bl_options = {'INTERNAL'}

    effect: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    source: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    path: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    stamp: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})
    connection: bpy.props.StringProperty(options={'SKIP_SAVE', 'HIDDEN'})

    def execute(self, context):
        from . import scenario_save, spawn_settings
        draft = spawn_settings.draft_for(context.scene)
        controller = controller_for(context, draft) if draft else None
        try:
            if not controller or (draft.source, str(controller.session.pid)) != (self.source, self.connection):
                raise ValueError('The scenario or Sapien session changed. Reopen the sound effect browser.')
            if KIND in presets.drafts(draft):
                raise ValueError('Save and reload Sapien to audition the edited collection.')
            scenario_save.require_sapien_save_connection(context, Path(draft.source))
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root,
                                                     game='reach', must_exist=True) as doc:
                selected = draft.sound_effects or sound.project_default(doc)
                stamp = sound.stamp(draft.root, selected)
                if (selected != self.path or not stamp or repr(stamp) != self.stamp
                        or controller.state.get('sound_effect_reference') != (selected, stamp)):
                    raise ValueError('Save and reload Sapien to use the selected sound effect collection.')
                matches = [effect for effect in sound.effects(doc, selected) if effect.name.casefold() == self.effect.casefold()]
                if len(matches) != 1 or not self.effect or self.effect == '<empty>':
                    raise ValueError('Choose a uniquely named sound effect.')
                effect = matches[0]
                for path in (effect.radio, *(component[0] for component in effect.components)):
                    if path and not (Path(draft.root) / path).is_file():
                        raise ValueError(f'The selected effect references a missing tag: {path}')
            if _busy(controller.session.pid):
                raise ValueError('Wait for the current Halo Bridge command.')
            command = f'(sound_start_timed_global_effect {quote(effect.name)} 1 1)'
            return self._start(context, controller.session, controller.session.submit(command, timeout=5))
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}


CLASSES = (NWO_SoundEffectChoice, NWO_SoundEffectComponent, NWO_SoundEffectFields, NWO_UL_SoundEffectComponents,
           NWO_OT_ChangeSoundEffectComponent, NWO_OT_EditScenarioSoundEffect, NWO_OT_BrowseScenarioSoundEffects,
           NWO_OT_PreviewScenarioSoundEffect)
