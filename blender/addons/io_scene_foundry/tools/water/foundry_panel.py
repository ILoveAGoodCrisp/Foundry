"""The water generator inside Foundry's Object properties.

Foundry's Object tab (ui/panel/__init__.py, draw_object_properties) calls draw_section() for Water
mesh objects, between the water type settings and the Mesh Properties box."""

import bpy
from bpy.props import BoolProperty, StringProperty


WATER_MESH = "_connected_geometry_mesh_type_water_surface"
OPEN_PROP = "hwt_foundry_open"


def is_foundry_water(ob):
    try:
        return ob is not None and ob.type == "MESH" and ob.nwo.mesh_type == WATER_MESH
    except AttributeError:
        return False


class _Proxy:
    """Stands in for a panel instance so a panel class's draw() can draw into any layout."""

    def __init__(self, cls, layout):
        self._cls = cls
        self.layout = layout

    def __getattr__(self, name):
        return getattr(self._cls, name)


def _children():
    from . import water_ui
    classes = list(water_ui.embedded_panels)
    kids = {}
    for c in classes:
        kids.setdefault(getattr(c, "bl_parent_id", ""), []).append(c)
    return kids


def _draw_panel(layout, context, cls, kids, nested):
    if hasattr(cls, "poll"):
        try:
            if not cls.poll(context):
                return
        except Exception:  # noqa: BLE001
            return
    closed = "DEFAULT_CLOSED" in getattr(cls, "bl_options", set())
    if nested:
        header, body = layout.panel("hwt_fd_" + cls.__name__, default_closed=closed)
        header.label(text=cls.bl_label)
    else:
        body = layout
    if body is None:
        return
    cls.draw(_Proxy(cls, body), context)
    for k in kids.get(getattr(cls, "bl_idname", cls.__name__), ()):
        _draw_panel(body, context, k, kids, True)


def _is_physics_water(ob):
    """Water Type Physics, or a physics volume the generator made."""
    try:
        return str(ob.nwo.water_type) == "PHYSICS" or bool(ob.get("hwt_physics_source"))
    except Exception:  # noqa: BLE001
        return False


def draw_section(layout, context, ob):
    """Our part of Foundry's Object tab for one water object."""
    if not getattr(ob, OPEN_PROP, False):
        row = layout.row()
        row.scale_y = 1.3
        op = row.operator("hwt.foundry_tool", text="Generate Water Properties", icon="MOD_OCEAN")
        op.object, op.open = ob.name, True
        return
    head = layout.row(align=True)
    head.label(text="Water Generator", icon="MOD_OCEAN")
    op = head.operator("hwt.foundry_tool", text="Close", icon="X")
    op.object, op.open = ob.name, False
    if not hasattr(context.scene, "hwt"):
        layout.label(text="The water tools aren't registered: restart Blender", icon="ERROR")
        return
    if _is_physics_water(ob):
        # a physics-only water mesh: the generator's tools are for water surfaces
        box = layout.box()
        box.label(text="Select water surface mesh(es)", icon="INFO")
        box.operator("hwt.select_water", icon="RESTRICT_SELECT_OFF")
        return
    kids = _children()
    for root in kids.get("", ()):
        try:
            _draw_panel(layout.column(), context, root, kids, root.__name__ != "HWT_PT_main")
        except Exception as ex:  # noqa: BLE001  (never break Foundry's Object tab)
            layout.label(text="Water generator: %s" % ex, icon="ERROR")


class HWT_OT_foundry_tool(bpy.types.Operator):
    """Show or hide the water generator in Foundry's Object properties for this object"""
    bl_idname = "hwt.foundry_tool"
    bl_label = "Generate Water Properties"
    bl_options = {"INTERNAL"}

    object: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    open: BoolProperty(default=True, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, props):
        if props.open:
            return "Open the water generator here: UV setup, global shape and water color textures, painting, export and physics volumes"
        return "Close the water generator and return the Object properties to normal"

    def execute(self, context):
        ob = bpy.data.objects.get(self.object) or context.object
        if ob is None:
            return {"CANCELLED"}
        setattr(ob, OPEN_PROP, bool(self.open))
        for area in context.screen.areas if context.screen else ():
            area.tag_redraw()
        return {"FINISHED"}


classes = (HWT_OT_foundry_tool,)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    setattr(bpy.types.Object, OPEN_PROP, BoolProperty(
        name="Water Generator Open", default=False, options={"HIDDEN"},
        description="The water generator is shown in Foundry's Object properties for this object"))


def unregister():
    if hasattr(bpy.types.Object, OPEN_PROP):
        delattr(bpy.types.Object, OPEN_PROP)
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
