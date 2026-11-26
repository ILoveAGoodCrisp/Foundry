"""Temporary cue activation and opt-in live recipient inspection."""
import time
from collections import Counter
import bpy


def controller(context):
    from .. import game_view
    view=game_view._live;c=getattr(view,'sapien_sync',None)
    return c if c and not c.closed and not c.failed and c.view.scene==context.scene else None


class NWO_OT_CuePreview(bpy.types.Operator):
    bl_idname='nwo.cue_preview';bl_label='Preview AI Cue'
    bl_description='Change only the running cue effect; no tag or Blender authoring changes'
    action:bpy.props.EnumProperty(items=(('1','Activate','Apply this cue to eligible running AI'),
        ('2','Remove','Remove the effect without erasing AI'),('3','Use Authored State','Clear the temporary override'),
        ('0','Refresh','Inspect current recipients once')))
    @classmethod
    def poll(cls,context):
        from . import cues
        return controller(context) is not None and cues.selected(context) is not None
    def execute(self,context):
        from . import cues
        c=controller(context)
        c.cues.preview.pending=(cues.selected(context)[cues.ROW],int(self.action))
        c.cues.preview.due=0
        return {'FINISHED'}


def draw(layout,context):
    from . import cues
    c=controller(context);box=layout.box();box.label(text='Live Preview',icon='PLAY')
    if c is None:box.label(text='Connect Sapien Live View to preview.');return
    row=box.row(align=True)
    row.operator('nwo.cue_preview',text='Activate',icon='PLAY').action='1'
    row.operator('nwo.cue_preview',text='Remove',icon='PAUSE').action='2'
    box.operator('nwo.cue_preview',text='Use Authored State',icon='LOOP_BACK').action='3'
    row=box.row(align=True);row.prop(context.window_manager,'nwo_cue_inspect',text='Inspect Live')
    row.operator('nwo.cue_preview',text='',icon='FILE_REFRESH').action='0'
    preview=c.cues.preview;data=preview.snapshot;ob=cues.selected(context)
    if c.cues.dirty:box.label(text='Waiting for edits to sync…');return
    if c.cues.error:box.label(text=c.cues.error,icon='ERROR');return
    if not data or not ob or data['uid']!=ob[cues.ROW]:return
    if data.get('error'):box.label(text=data['error'],icon='INFO');return
    if not data['available']:box.label(text='Cue runtime is not ready.',icon='INFO');return
    box.label(text=('Active' if data['active'] else 'Inactive')+(' · Preview override' if data['preview'] else ''))
    receivers=data['receivers'];box.label(text=f'{len(receivers)} receiving AI'+(' (limited)' if data['truncated'] else ''))
    if not context.window_manager.nwo_cue_inspect:box.label(text=f'Snapshot · {int(time.monotonic()-preview.received)}s ago')
    squads=Counter(r.get('squad_name') or 'Unassigned AI' for r in receivers)
    for name,count in list(squads.items())[:8]:box.label(text=f'{name} · {count} AI',icon='ARMATURE_DATA')
    if len(squads)>8:box.label(text=f'…and {len(squads)-8} more squads')
    if data['invalid']:box.label(text='Some recipients changed; refresh inspection.',icon='INFO')
    box.label(text='Preview is temporary and is not saved.')


def register():
    bpy.utils.register_class(NWO_OT_CuePreview)
    bpy.types.WindowManager.nwo_cue_inspect=bpy.props.BoolProperty(name='Inspect Live',default=False,options={'SKIP_SAVE'},
        description='Inspect only the selected cue twice per second; disabled by default')


def unregister():
    del bpy.types.WindowManager.nwo_cue_inspect
    bpy.utils.unregister_class(NWO_OT_CuePreview)
