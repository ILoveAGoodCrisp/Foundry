"""Convert existing authored materials in place, keeping their names."""
import bpy
import json
import textwrap

from .. import utils
from .material_conversion import convert_material, detect_game, REPORT_KEY
from .material_conversion.model import GAME_PROFILES, ConversionResult, Diagnostic, Status


def scoped_slots(context, scope):
    """Find materials in scope without changing their slot assignments."""
    if scope == 'ACTIVE':
        ob = context.object
        if ob is not None and ob.library is None and ob.active_material is not None:
            yield ob.material_slots[ob.active_material_index]
        return
    objects = context.selected_objects if scope == 'SELECTED' else context.scene.objects
    for ob in objects:
        if ob.library is None and ob.is_editable:
            yield from (slot for slot in ob.material_slots if slot.material is not None)


class NWO_OT_ConvertMaterialGame(bpy.types.Operator):
    bl_idname = 'nwo.convert_material_game'
    bl_label = 'Convert Materials to Project Game'
    bl_description = ('Convert current Blender materials to the project game in place, keeping their names. '
                      'Older materials can use their original shader tags as read-only conversion sources')
    bl_options = {'REGISTER', 'UNDO'}

    scope: bpy.props.EnumProperty(name='Materials', items=(
        ('ACTIVE', 'Active Material', 'Convert the active material'),
        ('SELECTED', 'Selected Objects', 'Convert materials assigned to selected objects'),
        ('SCENE', 'Scene Objects', 'Convert materials assigned to local scene objects')))
    source_game: bpy.props.EnumProperty(name='Source Game', items=[
        ('AUTO', 'Detect from Nodes', 'Identify the game from shader group metadata'),
        *((game, profile.name, '') for game, profile in GAME_PROFILES.items())])
    h3_mode: bpy.props.EnumProperty(name='Halo 3 Shaders', items=(
        ('PRESERVE', 'Preserve Halo 3 Textures and Fresnel',
         'Use first-load Fresnel values and retain Halo 3 texture inputs for specular masks, foliage and painted water banks'),
        ('SAVED', 'Reach Saved Upgrade', 'Match the shader Reach saves and reopens'),
        ('DIRECT', 'Reach Direct Load', 'Use native slots and the Fresnel exponent Reach reads on first load')),
        default='PRESERVE', options={'SKIP_SAVE'})
    material_name: bpy.props.StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return (context.scene is not None and context.mode == 'OBJECT' and utils.current_project_valid()
                and not utils.get_scene_props().export_in_progress)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=440)

    def draw(self, context):
        project = utils.get_project(use_external=False)
        self.layout.label(text='Destination: ' + GAME_PROFILES[project.game].name)
        self.layout.prop(self, 'scope')
        self.layout.prop(self, 'source_game')
        if project.game == 'reach' and self.source_game in {'AUTO', 'halo3'}:
            self.layout.prop(self, 'h3_mode')
        self.layout.label(text='Unsupported effects use an approximate surface.')
        self.layout.label(text='Materials are updated in place for all objects using them.')

    def execute(self, context):
        project = utils.get_project(use_external=False)
        if project is None or project.game not in GAME_PROFILES:
            self.report({'ERROR'}, 'Select a supported destination project first')
            return {'CANCELLED'}
        materials = {slot.material for slot in scoped_slots(context, self.scope)}
        # A pinned material panel can edit a material without an active object.
        explicit = bpy.data.materials.get(self.material_name) if self.scope == 'ACTIVE' else None
        if explicit is not None:
            materials = {explicit}
        if not materials:
            self.report({'WARNING'}, 'No materials in the selected scope')
            return {'CANCELLED'}
        converted, skipped, unchanged, reports = 0, 0, 0, []
        for material in sorted(materials, key=lambda value: value.name):
            source_game = detect_game(material) if self.source_game == 'AUTO' else self.source_game
            if material.library is not None or not material.is_editable:
                skipped += 1
                result = ConversionResult(source_game, project.game, status=Status.UNSUPPORTED,
                    diagnostics=[Diagnostic('linked_material', 'Make the linked material local before converting', 'error')])
                reports.append({'material': material.name, **result.as_dict()})
                continue
            if source_game == project.game:
                unchanged += 1
                reports.append({'material': material.name, **ConversionResult(source_game, project.game).as_dict()})
                continue
            result = convert_material(material, source_game, project.game, project=project,
                                      h3_mode=self.h3_mode)
            reports.append({'material': material.name, **result.as_dict()})
            if not result.converted:
                skipped += 1
            else:
                converted += 1
        context.scene['foundry_material_conversion_batch_report'] = json.dumps(reports)
        self.report({'INFO'}, f'Converted {converted} materials to {GAME_PROFILES[project.game].name}; '
                    f'{unchanged} already use that game; {skipped} skipped')
        return {'FINISHED'} if converted else {'CANCELLED'}


class NWO_OT_MaterialConversionReport(bpy.types.Operator):
    bl_idname = 'nwo.material_conversion_report'
    bl_label = 'Material Conversion Report'
    bl_description = 'Read the conversion route, approximations and unsupported features; keep a full copy in a Blender text block'
    material_name: bpy.props.StringProperty(options={'HIDDEN'})

    def reports(self, context):
        material = bpy.data.materials.get(self.material_name) if self.material_name else None
        try:
            if material is not None and material.get(REPORT_KEY):
                return [{'material': material.name, **json.loads(material[REPORT_KEY])}]
            return json.loads(context.scene.get('foundry_material_conversion_batch_report', '[]'))
        except (TypeError, ValueError):
            return []

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=680, confirm_text='Keep Full Report')

    def draw(self, context):
        reports = self.reports(context)
        if not reports:
            self.layout.label(text='No conversion report is available yet.')
            return
        for result in reports[:5]:
            box = self.layout.box()
            box.label(text=result['material'] + ': ' + result['status'].replace('_', ' '))
            box.label(text=f"{result['source_game']} → {result['target_game']} · {result.get('template') or 'Source retained'}")
            for diagnostic in result.get('diagnostics', [])[:5]:
                for line in textwrap.wrap(diagnostic['message'], 90):
                    box.label(text=line)
            if len(result.get('diagnostics', [])) > 5:
                box.label(text='Additional details are included in the full report.')
        if len(reports) > 5:
            self.layout.label(text=f'{len(reports) - 5} more materials are included in the full report.')

    def execute(self, context):
        lines = []
        for result in self.reports(context):
            lines.extend((result['material'], f"{result['source_game']} → {result['target_game']}: {result['status']}",
                          f"Family: {result.get('family', '')}; route: {result.get('strategy', '')}; template: {result.get('template', '')}"))
            lines.extend('- ' + note['message'] for note in result.get('diagnostics', []))
            lines.append('')
        document = bpy.data.texts.get('Material Conversion Report') or bpy.data.texts.new('Material Conversion Report')
        document.clear()
        document.write('\n'.join(lines))
        self.report({'INFO'}, 'Full report saved in Blender’s Text Editor as Material Conversion Report')
        return {'FINISHED'}
