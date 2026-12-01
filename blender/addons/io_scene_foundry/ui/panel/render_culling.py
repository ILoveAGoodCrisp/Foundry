"""On-demand render culling operators and the Foundry Tools section."""
import json
import bpy
from ...tools import render_culling


class NWO_OT_RenderCullingAnalyse(bpy.types.Operator):
    bl_idname = 'nwo.render_culling_analyse'
    bl_label = 'Analyse Scene'
    bl_description = 'Estimate removable mesh geometry without changing render visibility'
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and context.mode == 'OBJECT'

    def execute(self, context):
        settings = context.scene.nwo.render_culling
        try:
            result = render_culling.analyse(context, settings)
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        settings.report = json.dumps(result.report)
        self.report({'INFO'}, f"{result.report['eligible']} objects eligible; "
                    f"{result.report['reduction']:.1f}% estimated mesh triangle reduction")
        return {'FINISHED'}


class NWO_OT_RenderCullingApply(bpy.types.Operator):
    bl_idname = 'nwo.render_culling_apply'
    bl_label = 'Apply Culling'
    bl_description = 'Reanalyse and hide eligible objects from rendering; save their original visibility for restoration'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and context.mode == 'OBJECT'

    def execute(self, context):
        settings = context.scene.nwo.render_culling
        try:
            result = render_culling.apply(context, settings)
        except ValueError as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        settings.report = json.dumps(result.report)
        self.report({'INFO'}, f"Culled {result.report['eligible']} mesh objects; original visibility saved")
        return {'FINISHED'}


class NWO_OT_RenderCullingRestore(bpy.types.Operator):
    bl_idname = 'nwo.render_culling_restore'
    bl_label = 'Restore Original Visibility'
    bl_description = 'Restore every visibility record saved by Render Culling in this scene, regardless of current scope'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and bool(context.scene.nwo.render_culling.records)

    def execute(self, context):
        count, skipped = render_culling.restore(context.scene.nwo.render_culling)
        self.report({'INFO'}, f'Restored {count} objects' + (f'; {skipped} read-only records retained' if skipped else ''))
        return {'FINISHED'}


class NWO_OT_RenderCullingCollection(bpy.types.Operator):
    bl_idname = 'nwo.render_culling_collection'
    bl_label = 'Edit Culling Collections'
    bl_options = {'REGISTER', 'UNDO'}
    kind: bpy.props.EnumProperty(items=(('collections', 'Scope', ''), ('exclusions', 'Exclusions', ''),
                                      ('occluders', 'Occluders', '')))
    index: bpy.props.IntProperty(default=-1)

    def execute(self, context):
        entries = getattr(context.scene.nwo.render_culling, self.kind)
        if self.index < 0:
            entries.add()
        elif self.index < len(entries):
            entries.remove(self.index)
        return {'FINISHED'}


def _collections(layout, settings, kind, label):
    row = layout.row()
    row.label(text=label)
    row.operator('nwo.render_culling_collection', text='', icon='ADD').kind = kind
    for index, entry in enumerate(getattr(settings, kind)):
        row = layout.row(align=True)
        row.prop(entry, 'collection', text='')
        operator = row.operator('nwo.render_culling_collection', text='', icon='REMOVE')
        operator.kind, operator.index = kind, index


def draw(layout, context):
    settings = context.scene.nwo.render_culling
    layout.prop(context.scene, 'camera', text='Camera')
    layout.prop(settings, 'scope')
    if settings.scope == 'COLLECTIONS':
        _collections(layout, settings, 'collections', 'Collections (including children)')
    _collections(layout, settings, 'exclusions', 'Never Cull Collections')
    layout.prop(settings, 'frustum')
    row = layout.row()
    row.enabled = settings.frustum
    row.prop(settings, 'margin')
    layout.prop(settings, 'distance')
    row = layout.row()
    row.enabled = settings.distance
    row.prop(settings, 'max_distance')
    layout.prop(settings, 'occlusion')
    if settings.occlusion:
        box = layout.box()
        _collections(box, settings, 'occluders', 'Occluder Collections (empty = scene)')
        box.prop(settings, 'occlusion_budget')
        box.label(text='Only retained opaque surfaces block the view.')
        box.label(text='Gaps and uncertain coverage keep objects visible.')
        box.label(text='Level collections can speed up analysis.')
    layout.prop(settings, 'animation')
    layout.prop(settings, 'preserve_lighting')
    if settings.preserve_lighting:
        layout.label(text='Most meshes are retained to protect lighting.', icon='INFO')
    else:
        layout.label(text='May change shadows, reflections and bounce light.', icon='ERROR')
    if settings.animation == 'CURRENT':
        layout.label(text='Current-frame snapshot; reapply after camera changes.')
    else:
        layout.label(text='Every frame is checked; large ranges may take time.')
    row = layout.row(align=True)
    row.operator('nwo.render_culling_analyse', icon='VIEWZOOM')
    row.operator('nwo.render_culling_apply', icon='RESTRICT_RENDER_ON')
    layout.operator('nwo.render_culling_restore', icon='LOOP_BACK')
    if settings.records:
        layout.label(text=f'{len(settings.records)} saved visibility records')
    if settings.report:
        report = json.loads(settings.report)
        box = layout.box()
        box.label(text=f"Last analysis: {report['camera']}")
        box.label(text=f"Frames {report['first']}–{report['last']} ({report['frames']} evaluated)")
        box.label(text=f"Mesh objects evaluated: {report['evaluated']} / {report['scoped']}")
        box.label(text=f"Inside camera frustum: {report['inside']}" if report['frustum_available'] else 'Inside camera frustum: unavailable')
        box.label(text=f"Eligible for culling: {report['eligible']}")
        if report.get('occlusion'):
            box.label(text=f"Eligible through occlusion: {report['occluded']}")
            box.label(text=f"Opaque blockers: {report['occluders']} objects")
            box.label(text=f"Blocker triangles (peak): {report['occlusion_triangles']:,}")
            if not report['occluders']:
                box.label(text='No usable opaque blockers.', icon='INFO')
                box.label(text='Check materials and collection choices.')
            if report['occlusion_limited_geometry'] or report['occlusion_limited_queries']:
                box.label(text='Occlusion limits reached.', icon='INFO')
                box.label(text='Uncertain objects were retained.')
        box.label(text=f"Eligible triangles: {report['triangles']:,}")
        box.label(text=f"Estimated mesh reduction: {report['reduction']:.1f}%")
        if not report.get('complete_geometry', True):
            box.label(text='Partial estimate: instances/unsupported geometry omitted.')
        box.label(text=f"Already hidden: {report['hidden']}")
        for reason, count in sorted(report['protected'].items()):
            box.label(text=f'{reason}: {count}')
        box.label(text='Triangle estimate, not a render-time prediction.', icon='INFO')
        if report['frames'] > 1:
            box.label(text='Uses each mesh’s peak evaluated triangle count.')
        box.label(text='Apply always checks the scene again.')
