import bpy
from ...rendering.light_conversion import switch_lights

class NWO_OT_HaloLightToggle(bpy.types.Operator):
    bl_idname = "nwo.halo_light_toggle"
    bl_label = "Halo Light Toggle"
    bl_description = "Switch lights between Halo and Blender previews, preserving both versions for switching back. Halo previews require Cycles; native falloff is an approximation"
    bl_options = {"UNDO", "REGISTER"}

    @classmethod
    def poll(cls, context):
        return context.scene is not None
    
    toggle_on: bpy.props.BoolProperty(
        name="On",
        default=True,
    )

    scope: bpy.props.EnumProperty(name="Lights", default='SELECTED', items=[
        ('SELECTED', 'Selected', 'Switch selected light objects'),
        ('SCENE', 'Entire Scene', 'Switch all lights in this scene, including hidden lights'),
    ])

    # Keep the scope argument for existing callers while presenting a checkbox.
    selected_only: bpy.props.BoolProperty(
        name="Selected Only",
        description="Only switch selected light objects",
        get=lambda self: self.scope == 'SELECTED',
        set=lambda self, value: setattr(self, 'scope', 'SELECTED' if value else 'SCENE'),
    )

    def invoke(self, context, event):
        title = 'To Halo Lights' if self.toggle_on else 'To Blender Lights'
        return context.window_manager.invoke_props_dialog(self, width=320, title=title)

    def draw(self, context):
        self.layout.prop(self, 'selected_only')

    def execute(self, context):
        
        objects = context.scene.objects if self.scope == 'SCENE' else context.selected_objects
        converted, skipped = switch_lights(objects, self.toggle_on)
        mode = 'Halo' if self.toggle_on else 'Blender'
        message = f"Switched {converted} light{'' if converted == 1 else 's'} to {mode}"
        if skipped:
            message += f"; skipped {skipped} lights that could not be edited"
        self.report({'INFO'}, message)
        
        return {"FINISHED"}
