"""Reference Layers: show neighbouring split files as read-only geometry.

After a File Split, each layer/BSP blend only contains its own collection,
so nothing around it is visible while editing. These operators link the
layer collections of the sibling split blends into an Exclude collection
in the current file. The linked data is read-only, it is skipped on export,
and because only each sibling's own layer collections are linked (never its
Reference Layers collection), files never pull each other in recursively.
"""

import os
from pathlib import Path

import bpy

from .. import utils

REFERENCE_KEY = "foundry_reference_layers"
REFERENCE_NAME = "Reference Layers"
REFERENCE_FILE_KEY = "foundry_reference_file"
LAYER_TYPES = {'permutation', 'region'}


def _norm(path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def get_reference_collection(scene, create=False):
    for coll in scene.collection.children:
        if coll.library is None and coll.get(REFERENCE_KEY):
            return coll
    if not create:
        return None
    coll = bpy.data.collections.new(REFERENCE_NAME)
    coll[REFERENCE_KEY] = True
    coll.nwo.type = 'exclude'
    coll.hide_select = True
    coll.color_tag = 'COLOR_07'
    scene.collection.children.link(coll)
    return coll


def sibling_blends() -> list[Path]:
    """Every other .blend next to the current file (the split layer/BSP files)."""
    current = _norm(bpy.data.filepath)
    folder = Path(bpy.data.filepath).parent
    return sorted((p for p in folder.glob("*.blend") if _norm(p) != current),
                  key=lambda p: p.name.lower())


def reference_groups(ref) -> dict[str, bpy.types.Collection]:
    """Per-file groups inside the reference collection, keyed by normalised path."""
    groups = {}
    if ref is None:
        return groups
    for group in ref.children:
        rel = group.get(REFERENCE_FILE_KEY)
        if group.library is None and rel:
            groups[_norm(bpy.path.abspath(rel))] = group
    return groups


def group_library(group, path_key):
    for child in group.children:
        if child.library is not None:
            return child.library
    for library in bpy.data.libraries:
        if _norm(bpy.path.abspath(library.filepath)) == path_key:
            return library
    return None


def link_layers(path: Path, ref) -> bpy.types.Collection | None:
    """Link the top-level layer/BSP collections of one sibling file into a group in ref."""
    with bpy.data.libraries.load(str(path), link=True, relative=True) as (data_from, data_to):
        data_to.collections = [name for name in data_from.collections
                               if not name.startswith(REFERENCE_NAME)]

    linked = [c for c in data_to.collections if c is not None]
    layers = [c for c in linked if c.nwo.type in LAYER_TYPES]
    nested = set()
    for coll in layers:
        nested.update(coll.children_recursive)
    # Skip empty layer collections (split leaves many duplicate, empty ones).
    tops = [c for c in layers if c not in nested and c.all_objects]

    keep = set(tops)
    for coll in tops:
        keep.update(coll.children_recursive)
    unused = [c for c in linked if c not in keep and c.users == 0]
    if unused:
        bpy.data.batch_remove(unused)

    if not tops:
        return None

    group = bpy.data.collections.new(f"{path.stem} [ref]")
    group[REFERENCE_FILE_KEY] = bpy.path.relpath(str(path))
    ref.children.link(group)
    for coll in tops:
        group.children.link(coll)
    return group


_ID_TYPES = ("collections", "objects", "meshes", "materials", "node_groups", "images",
             "curves", "armatures", "actions", "textures", "lights", "cameras", "worlds")


def library_used_elsewhere(library) -> bool:
    """True if anything outside the library itself still uses its data, e.g. a
    decorator's exclusion collection linked from the same file as a reference."""
    ids = {i for attr in _ID_TYPES for i in getattr(bpy.data, attr, ()) if i.library == library}
    if not ids:
        return False
    for scene in bpy.data.scenes:  # drop view-layer entries for collections just removed
        for view_layer in scene.view_layers:
            view_layer.update()
    for id_, users in bpy.data.user_map(subset=ids).items():
        for user in users:
            if getattr(user, "library", None) == library:
                continue
            if isinstance(user, bpy.types.Scene):
                # A scene only counts if the data is really in it
                in_scene = (id_ in set(user.collection.children_recursive) if isinstance(id_, bpy.types.Collection)
                            else id_ in set(user.collection.all_objects) if isinstance(id_, bpy.types.Object)
                            else True)
                if not in_scene:
                    continue
            return True
    return False


def remove_group(group, path_key):
    """Remove a file's reference group; drop its library only if nothing else uses it."""
    library = group_library(group, path_key)
    bpy.data.collections.remove(group)
    if library is not None and not library_used_elsewhere(library):
        bpy.data.batch_remove([library])


class NWO_ReferenceLayerItem(bpy.types.PropertyGroup):
    filepath: bpy.props.StringProperty()
    use: bpy.props.BoolProperty(name="Show", default=True)
    linked: bpy.props.BoolProperty()


class NWO_OT_ReferenceLayers(bpy.types.Operator):
    bl_idname = "nwo.reference_layers"
    bl_label = "Reference Layers"
    bl_description = ("Links the other split layer/BSP blends in this folder into this file as "
                      "read-only, non-exported reference geometry. Choose which ones to show")
    bl_options = {"UNDO"}

    files: bpy.props.CollectionProperty(type=NWO_ReferenceLayerItem)

    @classmethod
    def poll(cls, context):
        return bool(bpy.data.filepath) and utils.nwo_asset_type() in ('model', 'scenario', 'sky')

    def invoke(self, context, _):
        siblings = sibling_blends()
        if not siblings:
            self.report({'WARNING'}, "No other .blend files found next to this file")
            return {'CANCELLED'}
        linked = reference_groups(get_reference_collection(context.scene))
        self.files.clear()
        for path in siblings:
            item = self.files.add()
            item.name = path.stem
            item.filepath = str(path)
            item.linked = _norm(path) in linked
            # First run: everything on. Later runs: keep the current choice.
            item.use = item.linked if linked else True
        return context.window_manager.invoke_props_dialog(self, width=350)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Show these layers as reference:")
        col = layout.column(align=True)
        for item in self.files:
            col.prop(item, "use", text=item.name)
        row = layout.row(align=True)
        row.label(text="Read-only, not exported", icon='INFO')

    def execute(self, context):
        ref = get_reference_collection(context.scene, create=True)
        linked = reference_groups(ref)
        added = removed = 0
        for item in self.files:
            key = _norm(item.filepath)
            if item.use and key not in linked:
                if not Path(item.filepath).exists():
                    self.report({'WARNING'}, f"Missing file: {item.filepath}")
                    continue
                if link_layers(Path(item.filepath), ref):
                    added += 1
                else:
                    self.report({'WARNING'}, f"No layer/BSP collections found in {item.name}")
            elif not item.use and key in linked:
                remove_group(linked[key], key)
                removed += 1

        if not ref.children:
            bpy.data.collections.remove(ref)

        self.report({'INFO'}, f"Reference layers: {added} added, {removed} removed")
        return {"FINISHED"}


class NWO_OT_ReloadReferenceLayers(bpy.types.Operator):
    bl_idname = "nwo.reload_reference_layers"
    bl_label = "Reload Reference Layers"
    bl_description = "Reloads the referenced layer files, e.g. after pulling other people's changes"

    @classmethod
    def poll(cls, context):
        return get_reference_collection(context.scene) is not None

    def execute(self, context):
        groups = reference_groups(get_reference_collection(context.scene))
        libs = {key: group_library(group, key) for key, group in groups.items()}
        libs = {k: v for k, v in libs.items() if v is not None}
        for library in libs.values():
            library.reload()
        self.report({'INFO'}, f"Reloaded {len(libs)} reference layer file(s)")
        return {"FINISHED"}


class NWO_OT_ClearReferenceLayers(bpy.types.Operator):
    bl_idname = "nwo.clear_reference_layers"
    bl_label = "Clear Reference Layers"
    bl_description = "Removes all reference layers from this file"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return get_reference_collection(context.scene) is not None

    def execute(self, context):
        ref = get_reference_collection(context.scene)
        for key, group in reference_groups(ref).items():
            remove_group(group, key)
        bpy.data.collections.remove(ref)
        self.report({'INFO'}, "Reference layers cleared")
        return {"FINISHED"}


classes = (
    NWO_ReferenceLayerItem,
    NWO_OT_ReferenceLayers,
    NWO_OT_ReloadReferenceLayers,
    NWO_OT_ClearReferenceLayers,
)
