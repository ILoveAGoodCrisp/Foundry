"""Inspect Reach multiplayer catalogue tags and choose a default vehicle set."""
from pathlib import Path
from textwrap import wrap

import bpy

from ...tags import scenario_multiplayer_catalogs as tags
from ...tags.scenario_volumes import fingerprint
from . import ai_frame_preview, multiplayer_metadata, world_references


def identity(context, draft):
    return str(context.scene.session_uid), draft.source, draft.root, draft.multiplayer_object_types


def load_catalogue(context, draft, *, compare=False):
    with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
        inherited = not draft.multiplayer_object_types
        project = ''
        if inherited or compare:
            try:
                project = tags.project_catalogue_path(document)
            except ValueError:
                if inherited:
                    raise
        path = project if inherited else draft.multiplayer_object_types
        if not path:
            raise ValueError('Project Globals has no multiplayer object type list.')
        location = document.tags_root / path
        stamp = fingerprint(location)
        data = tags.catalogue(document, path)
        if fingerprint(location) != stamp:
            raise ValueError('The multiplayer catalogue changed while opening it. Browse it again.')
        compared = None
        if project and project != path:
            try:
                compared = tags.catalogue(document, project)
            except ValueError:
                pass
    return path, stamp, data, compared


class NWO_MultiplayerRemapChoice(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    index: bpy.props.IntProperty()


class NWO_OT_InspectMultiplayerCatalogue(bpy.types.Operator):
    bl_idname = 'nwo.inspect_scenario_multiplayer_catalogue'
    bl_label = 'Browse Multiplayer Tags'
    bl_description = 'Inspect object IDs, weapon and vehicle sets, or the selected variant files'
    bl_options = {'INTERNAL'}

    variants: bpy.props.BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    family: bpy.props.EnumProperty(items=(('objects', 'Object IDs', ''), ('weapons', 'Weapon Sets', ''),
                                          ('vehicles', 'Vehicle Sets', '')), options={'SKIP_SAVE'})
    variant_type: bpy.props.EnumProperty(items=(('map_variants', 'Map Variants', ''), ('game_variants', 'Game Variants', '')),
                                         options={'SKIP_SAVE'})
    weapons: bpy.props.CollectionProperty(type=NWO_MultiplayerRemapChoice, options={'SKIP_SAVE'})
    vehicles: bpy.props.CollectionProperty(type=NWO_MultiplayerRemapChoice, options={'SKIP_SAVE'})
    weapon_set: bpy.props.StringProperty(name='Weapon Set', options={'SKIP_SAVE'})
    vehicle_set: bpy.props.StringProperty(name='Vehicle Set', options={'SKIP_SAVE'})
    search: bpy.props.StringProperty(name='Search', options={'SKIP_SAVE'})
    page: bpy.props.IntProperty(name='Page', min=1, default=1, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        from .spawn_settings import baseline, draft_for
        draft = draft_for(context.scene)
        if not draft or not draft.source:
            return {'CANCELLED'}
        try:
            self.binding = identity(context, draft)
            if self.variants:
                self.path = draft.variant_globals
                if not self.path:
                    return {'CANCELLED'}
                with ai_frame_preview.frame_document(context.scene, Path(draft.source), Path(draft.root)) as document:
                    self.filenames = tags.variant_filenames(document, self.path)
            else:
                self.path, self.stamp, self.catalogue, project = load_catalogue(context, draft, compare=True)
                self.inherited = not draft.multiplayer_object_types
                self.supports_vehicle_set = baseline(draft.baseline).default_vehicle_set is not None
                self.current_vehicle_set = draft.default_vehicle_set
                self.id_changes = None
                if project is not None:
                    shared = min(len(project.objects), len(self.catalogue.objects))
                    changed = sum(a != b for a, b in zip(project.objects, self.catalogue.objects))
                    self.id_changes = changed, len(self.catalogue.objects) - shared, len(project.objects) - shared
                for family, prop in (('weapons', 'weapon_set'), ('vehicles', 'vehicle_set')):
                    choices = getattr(self, family)
                    choices.clear()
                    active = ''
                    for index, remap in enumerate(self.catalogue.remaps[family]):
                        row = choices.add()
                        row.index = index
                        row.name = f'{remap.name} · {index}' if remap.name else f'Unnamed Set · {index}'
                        if family == 'vehicles' and remap.name and remap.name == draft.default_vehicle_set:
                            active = row.name
                    setattr(self, prop, active or (choices[0].name if choices else ''))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.page = 1
        return context.window_manager.invoke_popup(self, width=650)

    def catalogue_rows(self, layout):
        title = 'Project Catalogue' if self.inherited else 'Scenario Catalogue'
        layout.label(text=f'{title} · {self.path}', icon='PRESET')
        if self.id_changes and any(self.id_changes):
            changed, added, removed = self.id_changes
            layout.label(text=f'Compared with the project catalogue · {changed} changed, {added} added, {removed} missing IDs',
                         icon='INFO')
        layout.row(align=True).prop(self, 'family', expand=True)
        if self.family == 'objects':
            return tuple((f'{i} · {entry.name or "Unnamed"}', entry.path) for i, entry in enumerate(self.catalogue.objects))
        family = self.family
        prop = 'weapon_set' if family == 'weapons' else 'vehicle_set'
        layout.prop_search(self, prop, self, family)
        row = getattr(self, family).get(getattr(self, prop))
        if row is None:
            return ()
        table = self.catalogue.remaps[family][row.index]
        if family == 'vehicles' and self.supports_vehicle_set and table.name:
            button = layout.row()
            unique = sum(remap.name == table.name for remap in self.catalogue.remaps[family]) == 1
            if unique:
                button.enabled = self.current_vehicle_set != table.name
                op = button.operator('nwo.use_scenario_vehicle_set', text='Use as Map Default', icon='CHECKMARK')
                op.scene, op.scenario, op.root, op.reference = self.binding
                op.path, op.stamp, op.name = self.path, self.stamp, table.name
            else:
                button.label(text='This set name is shared by multiple rows.', icon='INFO')
        return tuple((source, f'→ {target}') for source, target in tags.remap_labels(self.catalogue, family, table))

    def draw(self, _context):
        layout = self.layout
        if self.variants:
            layout.label(text=self.path, icon='FILE')
            layout.row(align=True).prop(self, 'variant_type', expand=True)
            rows = tuple((name or 'Unnamed', '') for name in self.filenames[self.variant_type])
        else:
            rows = self.catalogue_rows(layout)
        if not rows:
            layout.label(text='No entries in the selected list.', icon='INFO')
            return
        layout.prop(self, 'search', icon='VIEWZOOM')
        query = self.search.casefold().strip()
        matches = [(name, detail) for name, detail in rows if query in name.casefold() or query in detail.casefold()]
        if not matches:
            layout.label(text='No matching entries.', icon='INFO')
            return
        pages = (len(matches) + 8) // 9
        page = min(self.page, pages)
        if pages > 1:
            row = layout.row(align=True)
            row.prop(self, 'page')
            row.label(text=f'of {pages}')
        for name, detail in matches[(page - 1) * 9:page * 9]:
            if detail:
                row = layout.split(factor=.32)
                row.label(text=name)
                lines = row.column(align=True)
                for line in wrap(detail, width=62):
                    lines.label(text=line)
            else:
                layout.label(text=name)


class NWO_OT_UseScenarioVehicleSet(bpy.types.Operator):
    bl_idname = 'nwo.use_scenario_vehicle_set'
    bl_label = 'Use as Map Default'
    bl_description = 'Assign this vehicle set to the scenario for variants that use Map Default'
    bl_options = {'UNDO', 'INTERNAL'}

    scene: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    scenario: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    root: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    reference: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    stamp: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        from .spawn_settings import baseline, draft_for
        draft = draft_for(context.scene)
        try:
            if not draft or (self.scene, self.scenario, self.root, self.reference) != identity(context, draft):
                raise ValueError('The scenario or its catalogue changed. Browse the vehicle sets again.')
            if baseline(draft.baseline).default_vehicle_set is None:
                raise ValueError('This scenario layout has no Default Vehicle Set setting.')
            path, stamp, data, _ = load_catalogue(context, draft)
            if ((path, stamp) != (self.path, self.stamp) or not self.name
                    or sum(row.name == self.name for row in data.remaps['vehicles']) != 1):
                raise ValueError('The vehicle set changed or is ambiguous. Browse the catalogue again.')
            draft.default_vehicle_set = self.name
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw(layout, draft, settings):
    fields = {prop: original for prop, original in zip(world_references.PROPERTIES, settings.environment_tags or ())
              if prop in world_references.MULTIPLAYER and original is not None}
    if not fields:
        return
    header, body = layout.panel('foundry_multiplayer_tags', default_closed=True)
    header.label(text='Multiplayer Tags')
    if body:
        pending = False
        for prop, original in fields.items():
            pending |= world_references.draw_reference(body, draft, prop, original)
            if prop == 'multiplayer_object_types':
                body.operator('nwo.inspect_scenario_multiplayer_catalogue', text='Browse Objects and Sets', icon='VIEWZOOM')
            elif draft.variant_globals:
                body.operator('nwo.inspect_scenario_multiplayer_catalogue', text='Browse Variant Files', icon='VIEWZOOM').variants = True
        if pending:
            body.label(text='Save and reload Live View to load the selected tags.', icon='INFO')
        if draft.scenario_type == 1:
            multiplayer_metadata.draw(body)


classes = (NWO_MultiplayerRemapChoice, NWO_OT_InspectMultiplayerCatalogue, NWO_OT_UseScenarioVehicleSet)
