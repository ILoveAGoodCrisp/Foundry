"""Edit map-wide tag references from the scenario workspace."""
from datetime import datetime
import json
from pathlib import Path

import bpy

from ...tags import scenario_world_references as tags
from ...file_browser import tag_file_filter
from ...tags.backend import read_only_tags
from ...tags.scenario import ScenarioDocument
from . import ai_frame_preview, environment_profiles


PERFORMANCE = ('game_performance', 'render_performance')
ENVIRONMENT = ('screen_effect', 'ambient_occlusion', 'atmosphere', 'camera_effects', 'sound_effects', 'interpolators')
MULTIPLAYER = ('multiplayer_object_types', 'variant_globals')
PROPERTIES = (*ENVIRONMENT, *PERFORMANCE, *MULTIPLAYER)
REFERENCE_FIELDS = dict(zip(PROPERTIES, tags.FIELDS, strict=True), required_resources=tags.REQUIRED_RESOURCES)
# Preserve the enum numbers used by earlier operator presets.
KINDS = tuple((prop, REFERENCE_FIELDS[prop][1], '', index) for index, prop in
              enumerate((*ENVIRONMENT, 'required_resources', *PERFORMANCE, *MULTIPLAYER)))


def changed_groups(edit):
    if edit is None:
        return ''
    changed = {prop for prop, before, after in zip(PROPERTIES, edit.before.environment_tags or (), edit.after.environment_tags or ())
               if before != after}
    groups = []
    if changed.intersection(ENVIRONMENT):
        groups.append('environment tags')
    if changed.intersection(PERFORMANCE):
        groups.append('performance profiles')
    if changed.intersection(MULTIPLAYER):
        groups.append('multiplayer tags')
    return ' and '.join(groups)


class NWO_OT_ScenarioEnvironmentTag(bpy.types.Operator):
    bl_idname = 'nwo.scenario_environment_tag'
    bl_label = 'Choose Scenario Tag Reference'
    bl_options = {'UNDO', 'INTERNAL'}

    kind: bpy.props.EnumProperty(items=KINDS)
    clear: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    restore: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    root: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    previous: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scene_id: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        return bool(draft and draft.source and draft.environment_tags_loaded)

    @classmethod
    def description(cls, context, properties):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene) if context else None
        path = getattr(draft, properties.kind, '') if draft else ''
        if properties.restore:
            return 'Restore this reference to its value before the pending edits'
        if properties.clear:
            return f'Unlink {path} from the scenario'
        if properties.kind == 'required_resources':
            return 'Choose the required tag list for the scenario cache build'
        if properties.kind == 'sound_effects':
            return 'Choose the named sound effects available when this scenario opens'
        if properties.kind in PERFORMANCE:
            return f'Choose the {REFERENCE_FIELDS[properties.kind][1].lower()} tag used when this map opens'
        return f'Choose a replacement for {path}' if path else 'Choose a tag from this project'

    def invoke(self, context, event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        self.source, self.root = draft.source, draft.root
        self.scene_id = str(context.scene.session_uid)
        self.previous = getattr(draft, self.kind)
        if self.clear or self.restore:
            return self.execute(context)
        self.filepath = str(Path(draft.root) / self.previous) if self.previous else draft.root + '\\'
        self.filter_glob = tag_file_filter(REFERENCE_FIELDS[self.kind][2])
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from .spawn_settings import baseline, draft_for, tags as settings_tags
        draft = draft_for(context.scene)
        try:
            settings = baseline(draft.baseline)
            field = REFERENCE_FIELDS[self.kind]
            if self.kind == 'required_resources':
                saved = settings.required_resources
            else:
                index = PROPERTIES.index(self.kind)
                if index >= len(settings.environment_tags or ()):
                    raise ValueError('Reopen Halo Mission Editing to load this scenario reference.')
                saved = settings.environment_tags[index]
            if saved is None:
                raise ValueError(f'{field[1]} is unavailable in this scenario draft.')
            if self.source and (self.source, self.root, self.previous, self.scene_id) != (
                    draft.source, draft.root, getattr(draft, self.kind), str(context.scene.session_uid)):
                raise ValueError('The scenario or its tag reference changed. Open the picker again.')
            path = ''
            if self.restore:
                path = saved
            elif not self.clear:
                selected = Path(self.filepath)
                if selected.is_absolute():
                    try:
                        selected = selected.relative_to(draft.root)
                    except ValueError:
                        raise ValueError('Choose a tag inside the project tags folder.') from None
                _, _, ext, code = field
                path = tags.reference_path(selected.as_posix(), {ext: code})
            suggestions = None
            needs_check = path != saved and (path or self.kind in {'interpolators', 'sound_effects'})
            if needs_check or self.kind == 'multiplayer_object_types':
                with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root,
                                                         game='reach', must_exist=True) as doc:
                    if needs_check and path:
                        tags.check_tag(doc, path, field, previous=saved)
                    if needs_check and self.kind == 'interpolators':
                        from ...tags.scenario_interpolators import check_replacement
                        check_replacement(doc, saved, path)
                    elif needs_check and self.kind == 'sound_effects':
                        from ...tags.scenario_sound_effects import check_replacement
                        check_replacement(doc, saved, path)
                    if self.kind == 'multiplayer_object_types':
                        suggestions = settings_tags.vehicle_set_names(doc, path)
            setattr(draft, self.kind, path)
            if self.kind in environment_profiles.drafts(draft):
                environment_profiles.set_edit(draft, self.kind)
            if suggestions is not None:
                draft.vehicle_set_names = json.dumps(suggestions)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw_reference(layout, draft, prop, original):
    row = layout.row(align=True)
    row.label(text=REFERENCE_FIELDS[prop][1])
    path = getattr(draft, prop)
    unlinked = 'Project Default' if prop == 'multiplayer_object_types' else 'Choose Tag'
    row.operator('nwo.scenario_environment_tag', text=Path(path).stem if path else unlinked,
                 icon='FILE_FOLDER').kind = prop
    if prop in {'screen_effect', 'ambient_occlusion', 'atmosphere', 'camera_effects'} and (path or original):
        row.operator('nwo.inspect_scenario_environment_profile', text='', icon='VIEWZOOM').kind = prop
        if path:
            editor = ('nwo.browse_environment_preset_rows' if prop in environment_profiles.ROW_LABELS
                      else 'nwo.edit_scenario_environment_profile')
            row.operator(editor, text='', icon='GREASEPENCIL').kind = prop
            if prop == 'screen_effect':
                row.operator('nwo.edit_screen_falloffs', text='', icon='IPO_BEZIER')
    if path:
        clear = row.operator('nwo.scenario_environment_tag', text='', icon='X')
        clear.kind, clear.clear = prop, True
    if path != original:
        restore = row.operator('nwo.scenario_environment_tag', text='', icon='LOOP_BACK')
        restore.kind, restore.restore = prop, True
    pending = environment_profiles.drafts(draft).get(prop)
    if pending is not None:
        status = layout.row(align=True)
        label = {'interpolators': 'Pending Interpolator Bank', 'sound_effects': 'Pending Sound Collection',
                 'game_performance': 'Pending Profile', 'render_performance': 'Pending Profile'}.get(prop, 'Pending Preset')
        status.label(text=f'{label} · {Path(pending.destination).stem}', icon='FILE')
        discard = status.operator('nwo.edit_scenario_environment_profile', text='', icon='X')
        discard.kind, discard.discard = prop, True
    return bool(pending or path != original)


class NWO_OT_InspectEnvironmentProfile(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_environment_profile'
    bl_label = 'Inspect Environment Settings'
    bl_description = 'Inspect the selected lighting or fog tag and compare it with the saved scenario reference'
    bl_options = {'INTERNAL'}

    kind: bpy.props.EnumProperty(items=tuple(item for item in KINDS
                                             if item[0] in {'screen_effect', 'ambient_occlusion', 'atmosphere', 'camera_effects'}))

    def underwater_choices(self, _context):
        return getattr(self, 'water_rows', ())

    water: bpy.props.EnumProperty(name='Underwater Setting', items=underwater_choices, options={'SKIP_SAVE'})

    def section_choices(self, _context):
        return getattr(self, 'sections', ())

    section: bpy.props.EnumProperty(name='Section', items=section_choices, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from .spawn_settings import baseline, draft_for
        draft = draft_for(context.scene)
        try:
            if not draft or not draft.source:
                raise ValueError('Load World Settings to inspect an environment tag.')
            fields = baseline(draft.baseline).environment_tags or ()
            index = PROPERTIES.index(self.kind)
            if index >= len(fields) or fields[index] is None:
                raise ValueError('This scenario layout does not include the selected environment reference.')
            self.selected, self.original = getattr(draft, self.kind), fields[index]
            self.owner = context.scene.session_uid, draft.source, draft.root, draft.baseline, draft.environment_profiles
            pending = environment_profiles.drafts(draft).get(self.kind)
            self.target = pending.destination if pending else self.selected
            with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as doc:
                field = REFERENCE_FIELDS[self.kind]
                if pending is not None:
                    preview, _ = environment_profiles.tags.project(doc, field, pending)
                    self.current = tags.environment_profile(doc, field, self.target, tag=preview)
                else:
                    self.current = tags.environment_profile(doc, field, self.selected) if self.selected else {}
                self.saved, self.saved_error = {}, ''
                if self.original and self.original != self.target:
                    try:
                        self.saved = tags.environment_profile(doc, field, self.original)
                    except ValueError as exc:
                        self.saved_error = str(exc)
            self.water_rows = []
            for heading in dict.fromkeys((*self.current, *self.saved)):
                if heading.startswith('Underwater setting '):
                    values = self.current.get(heading) or self.saved[heading]
                    name = values.get('Name') or heading
                    self.water_rows.append((heading, name, heading, len(self.water_rows)))
            if self.water_rows:
                self.water = self.water_rows[0][0]
            self.sections = []
            if self.kind in ('camera_effects', 'screen_effect'):
                self.sections = [(heading, heading, '', i) for i, heading in enumerate(dict.fromkeys((*self.current, *self.saved)))]
                if self.sections:
                    self.section = self.sections[0][0]
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=520)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if (not draft or self.owner != (context.scene.session_uid, draft.source, draft.root, draft.baseline, draft.environment_profiles)
                or self.selected != getattr(draft, self.kind)):
            self.layout.label(text='The scenario reference changed. Reopen the inspector.')
            return
        self.layout.label(text=self.target or 'The pending scenario has no override.')
        if self.original != self.target:
            self.layout.label(text=f'Saved reference · {self.original or "None"}')
        if self.saved_error:
            self.layout.label(text=self.saved_error, icon='INFO')
        if self.kind == 'screen_effect':
            self.draw_screen_preview(context, draft)
        if self.sections:
            self.layout.prop(self, 'section')
        for heading in dict.fromkeys((*self.current, *self.saved)):
            if self.sections and heading != self.section:
                continue
            if heading.startswith('Underwater setting ') and len(self.water_rows) > 1:
                if heading != self.water:
                    continue
                self.layout.prop(self, 'water')
            section = self.layout.column(align=True)
            header = section.row()
            header.label(text=heading)
            if self.saved:
                header.label(text='Pending')
                header.label(text='Saved')
            current, saved = self.current.get(heading, {}), self.saved.get(heading, {})
            for name in dict.fromkeys((*current, *saved)):
                row = section.row()
                row.label(text=name)
                for column in (current, saved) if self.saved else (current,):
                    value = column.get(name, '—')
                    row.label(text=Path(value).name if name == 'Fog bitmap' else value)
                if name == 'Fog bitmap' and name in current and name in saved and current[name] != saved[name]:
                    if Path(current[name]).name == Path(saved[name]).name:
                        section.label(text=f'Pending bitmap · {current[name]}')
                        section.label(text=f'Saved bitmap · {saved[name]}')

    def draw_screen_preview(self, context, draft):
        from .. import haloscript, haloscript_toggle
        from .world_interpolators import controller_for

        controller = controller_for(context, draft)
        if controller is None:
            return
        try:
            session = haloscript._selected(context)
        except (OSError, ValueError):
            return
        if session is not controller.session:
            return
        box = self.layout.box()
        box.label(text='Sapien Preview')
        controls = box.row(align=True)
        haloscript_toggle.draw(controls, context, 'QUICK:RENDER_SCREEN_EFFECTS', 'Render Screen Effects', session)
        haloscript_toggle.draw(controls, context, 'QUICK:SCREEN_EFFECTS_DEBUG', 'Diagnostics', session)
        if self.section.endswith(' · Falloffs'):
            box.label(text='Sapien’s global pass can bypass these falloffs.', icon='INFO')
        if self.target != self.original:
            box.label(text='Save and reload Sapien to preview the pending preset.', icon='INFO')


class NWO_OT_InspectPerformanceThrottles(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_performance_throttles'
    bl_label = 'Inspect Performance Throttles'
    bl_description = 'Read the selected tag’s stored profiles and limits'
    bl_options = {'INTERNAL'}

    kind: bpy.props.EnumProperty(items=tuple(item for item in KINDS if item[0] in PERFORMANCE))

    def entries(self, _context):
        return getattr(self, 'choices', ())

    entry: bpy.props.EnumProperty(name='Profile', items=entries, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        try:
            if not draft or not draft.source:
                raise ValueError('Load World Settings to inspect performance profiles.')
            self.assigned = getattr(draft, self.kind)
            self.owner = (context.scene.session_uid, draft.source, draft.root)
            field = REFERENCE_FIELDS[self.kind]
            self.default_profiles = ()
            self.default_path, self.default_error = '', ''
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root, game='reach', must_exist=True) as doc:
                try:
                    self.default_path = tags.project_performance_path(doc, field)
                    if self.default_path and self.default_path != self.assigned:
                        self.default_profiles = tags.performance_profiles(doc, field, self.default_path)
                except ValueError as exc:
                    if not self.assigned:
                        raise
                    self.default_error = str(exc)
                self.path = self.assigned or self.default_path
                if not self.path:
                    raise ValueError('The project globals do not assign a default for this profile.')
                self.profiles = tags.performance_profiles(doc, field, self.assigned) if self.assigned else self.default_profiles
            self.choices = [(str(i), f'Profile {i + 1}', '', i) for i in range(len(self.profiles))]
            if self.choices:
                self.entry = '0'
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=410)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or self.owner != (context.scene.session_uid, draft.source, draft.root) or getattr(draft, self.kind) != self.assigned:
            self.layout.label(text='The selected performance tag changed. Reopen the inspector.')
            return
        self.layout.label(text=Path(self.path).name)
        if not self.assigned:
            self.layout.label(text='Inherited from project globals')
        elif self.assigned == self.default_path:
            self.layout.label(text='The project default uses this tag.')
        elif self.default_error:
            self.layout.label(text=self.default_error, icon='INFO')
        elif self.default_path:
            self.layout.label(text=f'Project default · {self.default_path}')
        if not self.profiles:
            self.layout.label(text='This tag contains no profiles.')
            return
        if len(self.profiles) > 1:
            self.layout.prop(self, 'entry')
        index = int(self.entry)
        defaults = {}
        if self.assigned and self.default_profiles:
            if self.kind == 'game_performance':
                threshold = dict(self.profiles[index]).get('Minimum player count')
                matches = [profile for profile in self.default_profiles if dict(profile).get('Minimum player count') == threshold]
                if threshold is not None and len(matches) == 1:
                    defaults = dict(matches[0])
            elif index < len(self.default_profiles):
                defaults = dict(self.default_profiles[index])
            if not defaults:
                self.layout.label(text='The project default has no matching profile.')
        if defaults:
            row = self.layout.row()
            for heading in ('Setting', 'Scenario', 'Project'):
                row.label(text=heading)
        for name, value in self.profiles[index]:
            row = self.layout.row()
            row.label(text=name)
            row.label(text=value)
            if defaults:
                row.label(text=defaults.get(name, '—'))


class NWO_OT_InspectCacheResources(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_cache_resources'
    bl_label = 'Inspect Required Resources'
    bl_description = 'Inspect the selected list and compare its assets with Reach Tool’s last completed cache build'

    def reset_page(self, context):
        self.page = 1

    def filtered_paths(self):
        query = self.query.strip().casefold().replace('\\', '/')
        paths = self.result.resources.assets
        if self.result.completed_at is not None:
            if self.show == 'MISSING':
                paths = (p for p in paths if p not in self.result.included)
            elif self.show == 'INCLUDED':
                paths = (p for p in paths if p in self.result.included)
        return [p for p in paths if query in p]

    def limit_page(self, context):
        if hasattr(self, 'result'):
            last = max(1, (len(self.filtered_paths()) + 7) // 8)
            if self.page > last:
                self.page = last

    query: bpy.props.StringProperty(name='Find Tag', options={'SKIP_SAVE'}, update=reset_page)
    show: bpy.props.EnumProperty(name='Show', items=(
        ('ALL', 'All', ''), ('MISSING', 'Missing from Build', ''), ('INCLUDED', 'Included', '')),
        options={'SKIP_SAVE'}, update=reset_page)
    page: bpy.props.IntProperty(name='Page', default=1, min=1, options={'SKIP_SAVE'}, update=limit_page)

    def invoke(self, context, _event):
        from ... import utils
        from ...tags import scenario_cache_resources
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        if not draft or not draft.source or not draft.required_resources:
            self.report({'WARNING'}, 'Choose a required resources list in World Settings first.')
            return {'CANCELLED'}
        self.owner = (context.scene.session_uid, draft.source, draft.root, draft.required_resources)
        try:
            project = utils.get_project_path() if Path(utils.get_tags_path()).resolve() == Path(draft.root).resolve() else None
            with read_only_tags(), ScenarioDocument(draft.source, tags_root=draft.root, game='reach', must_exist=True) as doc:
                self.result = scenario_cache_resources.inspect(doc, draft.required_resources, project)
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=540)

    def draw(self, context):
        from .spawn_settings import draft_for
        draft = draft_for(context.scene)
        layout = self.layout
        if not draft or self.owner != (context.scene.session_uid, draft.source, draft.root, draft.required_resources):
            layout.label(text='The selected list changed. Reopen the inspector.')
            return
        result = self.result
        layout.label(text=draft.required_resources, icon='FILE')
        if result.resources.issues:
            for issue in result.resources.issues[:3]:
                layout.label(text=f'{issue.owner} · {issue.path}', icon='ERROR')
                layout.label(text=issue.detail)
            if len(result.resources.issues) > 3:
                layout.label(text=f'{len(result.resources.issues) - 3} additional source issues')
        assets = result.resources.assets
        if result.completed_at is None:
            layout.label(text=result.message, icon='INFO')
        else:
            date = datetime.fromtimestamp(result.completed_at).strftime('%Y-%m-%d %H:%M')
            layout.label(text=f'{len(result.included)} of {len(assets)} tags in the {date} build')
            layout.prop(self, 'show', expand=True)
        layout.prop(self, 'query', icon='VIEWZOOM')
        filtered = self.filtered_paths()
        if not filtered:
            layout.label(text='No matching tags.' if assets else 'No assets listed.')
            return
        pages = (len(filtered) + 7) // 8
        page = min(self.page, pages)
        if pages > 1:
            row = layout.row(align=True)
            row.prop(self, 'page')
            row.label(text=f'of {pages}')
        for path in filtered[(page - 1) * 8:page * 8]:
            row = layout.row(align=True)
            icon = 'FILE' if result.completed_at is None else ('CHECKMARK' if path in result.included else 'X')
            row.label(text=path, icon=icon)
            copy = row.operator('wm.context_set_string', text='', icon='COPYDOWN')
            copy.data_path, copy.value = 'window_manager.clipboard', path


def draw(layout, draft):
    from .spawn_settings import baseline
    saved = baseline(draft.baseline)
    header, body = layout.panel('foundry_scenario_environment_tags', default_closed=True)
    header.label(text='Environment Tags')
    if body:
        pending = []
        for prop, original in zip(PROPERTIES, saved.environment_tags or ()):
            if prop not in ENVIRONMENT:
                continue
            if original is not None and draw_reference(body, draft, prop, original):
                pending.append(prop)
            if prop == 'interpolators' and original is not None and draft.interpolators:
                body.operator('nwo.browse_scenario_interpolators', text='Interpolator Channels', icon='FCURVE')
            if prop == 'sound_effects' and original is not None:
                body.operator('nwo.browse_scenario_sound_effects',
                              text='Browse Effects' if draft.sound_effects else 'Browse Project Sound Effects', icon='SOUND')
        if pending:
            body.label(text='Save and reload Live View to preview changes.', icon='INFO')
    available = [(prop, saved_value) for prop, saved_value in zip(PROPERTIES, saved.environment_tags or ())
                 if prop in PERFORMANCE and saved_value is not None]
    if available:
        header, body = layout.panel('foundry_scenario_performance', default_closed=True)
        header.label(text='Performance')
        if body:
            changed = False
            for prop, original in available:
                box = body.box()
                changed |= draw_reference(box, draft, prop, original)
                label = 'Inspect Profiles' if getattr(draft, prop) else 'Inspect Project Default'
                row = box.row(align=True)
                row.operator('nwo.inspect_scenario_performance_throttles', text=label, icon='PRESET').kind = prop
                row.operator('nwo.edit_scenario_environment_profile', text='Edit Local Copy', icon='GREASEPENCIL').kind = prop
            if changed:
                body.label(text='Save and reload Live View to use the selected profiles.', icon='INFO')
    required = saved.required_resources
    if required is not None:
        header, body = layout.panel('foundry_scenario_cache_resources', default_closed=True)
        header.label(text='Cache Build')
        if body:
            if draw_reference(body, draft, 'required_resources', required):
                body.label(text='Save Scenario Tag to use this list in the next cache build.', icon='INFO')
            if draft.required_resources:
                body.operator('nwo.inspect_scenario_cache_resources', icon='VIEWZOOM')
