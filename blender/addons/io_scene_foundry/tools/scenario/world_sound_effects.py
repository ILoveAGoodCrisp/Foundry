"""Inspect named Reach audio effects and audition the loaded bank for one second."""
from collections import Counter
from pathlib import Path

import bpy

from ...game.reach_model import quote
from ...tags import scenario_sound_effects as sound
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from ..haloscript import _HaloScriptOperation, _busy
from .world_interpolators import controller_for


class NWO_OT_BrowseScenarioSoundEffects(bpy.types.Operator):
    bl_idname = 'nwo.browse_scenario_sound_effects'
    bl_label = 'Browse Sound Effects'
    bl_description = 'Inspect the active sound effect collection and audition a named effect in Sapien'
    bl_options = {'INTERNAL'}

    def choices(self, _context):
        return getattr(self, 'entries', ())

    entry: bpy.props.EnumProperty(name='Effect', items=choices, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        try:
            if not draft or not draft.source:
                raise ValueError('Load World Settings to browse sound effects.')
            self.owner = context.scene.session_uid, draft.root, draft.source, draft.sound_effects
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root,
                                                     game='reach', must_exist=True) as doc:
                self.path = draft.sound_effects or sound.project_default(doc)
                if not self.path:
                    raise ValueError('Neither the scenario nor the project globals assign a sound effect collection.')
                self.stamp = sound.stamp(draft.root, self.path)
                self.effects = sound.effects(doc, self.path)
            self.names = Counter(effect.name.casefold() for effect in self.effects)
            self.entries = [(str(i), effect.name or f'Unnamed effect {i + 1}', '', i) for i, effect in enumerate(self.effects)]
            if self.entries:
                self.entry = '0'
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=460)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or self.owner != (context.scene.session_uid, draft.root, draft.source, draft.sound_effects):
            self.layout.label(text='The sound effect collection changed. Reopen the browser.')
            return
        self.layout.label(text=self.path, icon='SOUND')
        if not draft.sound_effects:
            self.layout.label(text='Inherited from project globals')
        if not self.effects:
            self.layout.label(text='This collection contains no effects.')
            return
        self.layout.prop(self, 'entry')
        effect = self.effects[int(self.entry)]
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
        if controller and controller.state.get('sound_effect_reference') == (self.path, self.stamp):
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


CLASSES = (NWO_OT_BrowseScenarioSoundEffects, NWO_OT_PreviewScenarioSoundEffect)
