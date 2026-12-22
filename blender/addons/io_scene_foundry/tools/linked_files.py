"""Add Linked File: add a new, empty layer or BSP file to a parent blend after File Split.

The new collection is written to its own blend in the same folder File Split uses
(layers/ or bsps/), flagged as a child of this file, then linked back into the
parent. A new layer can be placed inside a BSP/region collection of the parent.
"""

import json
import os
import subprocess
from pathlib import Path


import bpy

from .. import utils
from .reference_layers import REFERENCE_FILE_KEY, REFERENCE_KEY, REFERENCE_NAME

LAYER_TYPES = {'region', 'permutation'}
ROOT = "__scene_root__"


def _walk_local(scene):
    """Yield (collection, parent) for the scene's collection tree, skipping
    Exclude collections and not descending into linked collections."""
    stack = [(child, scene.collection) for child in scene.collection.children]
    seen = set()
    while stack:
        coll, parent = stack.pop()
        if coll in seen or coll.nwo.type == 'exclude':
            continue
        seen.add(coll)
        yield coll, parent
        if coll.library is None:
            stack.extend((child, coll) for child in coll.children)


def is_split_parent(scene) -> bool:
    """True for a parent blend: it links BSP/layer collections from split files
    (outside of any Exclude collection, so Reference Layers don't count)."""
    if getattr(scene.nwo, "is_child_asset", False):
        return False
    return any(coll.library is not None and coll.nwo.type in LAYER_TYPES
               for coll, _ in _walk_local(scene))


def _norm(path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def sibling_layers(scene, folder: Path) -> dict:
    """Linked BSP/layer collections in this parent that come from files in folder,
    grouped by file (the new file's neighbours)."""
    folder_key = _norm(folder)
    found = {}
    for coll, _ in _walk_local(scene):
        if coll.library is None or coll.nwo.type not in LAYER_TYPES or not coll.all_objects:
            continue
        lib_path = Path(bpy.path.abspath(coll.library.filepath))
        if _norm(lib_path.parent) != folder_key:
            continue
        found.setdefault(lib_path.name, [])
        if coll not in found[lib_path.name]:
            found[lib_path.name].append(coll)
    return dict(sorted(found.items(), key=lambda kv: kv[0].lower()))


def build_reference_collection(siblings: dict):
    """A Reference Layers collection (same layout the Reference Layers operator
    makes) linking the sibling files' collections. Paths are relative to the
    new file, which sits in the same folder as its siblings."""
    ref = bpy.data.collections.new(REFERENCE_NAME)
    ref[REFERENCE_KEY] = True
    ref.nwo.type = 'exclude'
    ref.hide_select = True
    ref.color_tag = 'COLOR_07'
    made = [ref]
    for filename, colls in siblings.items():
        group = bpy.data.collections.new(f"{Path(filename).stem} [ref]")
        group[REFERENCE_FILE_KEY] = "//" + filename
        ref.children.link(group)
        for coll in colls:
            group.children.link(coll)
        made.append(group)
    return ref, made


def bsp_target(scene):
    """Where a new or linked BSP goes: the collection most existing BSPs sit in
    (local or linked BSPs alike), else the scene collection."""
    from collections import Counter
    parents = Counter(parent for coll, parent in _walk_local(scene)
                      if coll.nwo.type == 'region' and parent.library is None)
    return parents.most_common(1)[0][0] if parents else scene.collection


def split_folder(kind: str) -> Path:
    # Same folders File Split uses
    scenario = utils.nwo_asset_type() == 'scenario'
    if kind == 'layer':
        name = "layers" if scenario else "regions"
    else:
        name = "bsps" if scenario else "permutations"
    return Path(utils.get_asset_path_full(), name)


def kind_labels():
    if utils.nwo_asset_type() == 'scenario':
        return "Layer", "BSP"
    return "Permutation", "Region"


_parent_items_cache = []


def parent_items(self, context):
    _, bsp_label = kind_labels()
    items = [(ROOT, "Scene Collection", "Put the new layer at the top level of the scene", 'OUTLINER_COLLECTION', 0)]
    regions = sorted((coll for coll, _ in _walk_local(context.scene)
                      if coll.library is None and coll.nwo.type == 'region'),
                     key=lambda c: c.name.lower())
    for i, coll in enumerate(regions, start=1):
        items.append((coll.name, coll.name, f"Put the new layer inside the {coll.name} {bsp_label.lower()} collection", 'COLLECTION_COLOR_01', i))
    _parent_items_cache[:] = items  # keep strings alive for Blender
    return _parent_items_cache


_kind_items_cache = []


def kind_items(self, context):
    layer, bsp = kind_labels()
    _kind_items_cache[:] = [  # keep strings alive for Blender
        ('layer', layer, f"A new {layer.lower()} file in the {split_folder('layer').name} folder"),
        ('bsp', bsp, f"A new {bsp.lower()} file in the {split_folder('bsp').name} folder"),
    ]
    return _kind_items_cache



CHILD_IDENTITY_KEYS = ("asset_type", "sidecar_path", "scene_project")

# Runs inside a background Blender on the existing file, with the user's add-ons loaded,
# and sets the same Foundry scene properties File Split gives its child files: the child
# flag, the parent path and the parent's asset identity.
_MARK_CHILD_SCRIPT = r"""
import bpy, json, sys
data = json.loads(sys.argv[sys.argv.index("--") + 1])
nwo = getattr(bpy.context.scene, "nwo", None)
if nwo is None or not hasattr(nwo, "is_child_asset"):
    print("Foundry is not enabled in background Blender", file=sys.stderr)
    sys.exit(2)
print("FOUNDRY_PREVIOUS_PARENT:" + str(nwo.parent_asset))
nwo.is_child_asset = True
nwo.parent_asset = data["parent_asset"]
for key, value in data["identity"].items():
    try:
        setattr(nwo, key, value)
    except Exception as error:
        print(f"FOUNDRY_WARNING:{key}: {error}")
bpy.ops.wm.save_mainfile()
"""


def blender_binary() -> str:
    return bpy.app.binary_path


def mark_as_child(path: Path, scene) -> tuple[str, list[str]]:
    """Write the parent-child data into an existing blend without opening it here.
    -> (the file's previous parent_asset, warnings)."""
    identity = {}
    for key in CHILD_IDENTITY_KEYS:
        value = getattr(scene.nwo, key, None)
        if isinstance(value, (str, int, float, bool)):
            identity[key] = value
    data = json.dumps({"parent_asset": utils.relative_path(bpy.data.filepath), "identity": identity})
    result = subprocess.run(
        [blender_binary(), "--background", str(path),
         "--python-exit-code", "1", "--python-expr", _MARK_CHILD_SCRIPT, "--", data],
        capture_output=True, text=True, timeout=900,
    )
    if result.returncode != 0:
        tail = [line for line in (result.stderr or result.stdout).strip().splitlines() if line.strip()][-3:]
        raise RuntimeError(" / ".join(tail) or f"Blender exited with code {result.returncode}")
    previous, warnings = "", []
    for line in result.stdout.splitlines():
        if line.startswith("FOUNDRY_PREVIOUS_PARENT:"):
            previous = line.split(":", 1)[1].strip()
        elif line.startswith("FOUNDRY_WARNING:"):
            warnings.append(line.split(":", 1)[1].strip())
    return previous, warnings


def linked_library_keys() -> set:
    return {_norm(bpy.path.abspath(lib.filepath)) for lib in bpy.data.libraries}


def unlinked_blends(scene) -> list[Path]:
    """Blends in the split folders that this parent doesn't link."""
    linked = linked_library_keys()
    current = _norm(bpy.data.filepath)
    found = []
    for kind in ('layer', 'bsp'):
        folder = split_folder(kind)
        if folder.is_dir():
            for path in sorted(folder.glob("*.blend"), key=lambda p: p.name.lower()):
                key = _norm(path)
                if key not in linked and key != current:
                    found.append(path)
    return found


def link_existing(path: Path):
    """Link the top-level BSP/layer collections of an existing blend (never its
    Reference Layers). -> list of linked collections."""
    with bpy.data.libraries.load(str(path), link=True, relative=True) as (data_from, data_to):
        data_to.collections = [name for name in data_from.collections
                               if not name.startswith(REFERENCE_NAME) and not name.endswith(" [ref]")]
    linked = [c for c in data_to.collections if c is not None]
    layers = [c for c in linked if c.nwo.type in LAYER_TYPES]
    nested = set()
    for coll in layers:
        nested.update(coll.children_recursive)
    tops = [c for c in layers if c not in nested]
    # Split files can carry empty duplicate collections; skip them when there's real content.
    if any(c.all_objects for c in tops):
        tops = [c for c in tops if c.all_objects]
    keep = set(tops)
    for coll in tops:
        keep.update(coll.children_recursive)
    unused = [c for c in linked if c not in keep and c.users == 0]
    if unused:
        bpy.data.batch_remove(unused)
    return tops


_existing_items_cache = []


def existing_items(self, context):
    items = []
    try:
        for i, path in enumerate(unlinked_blends(context.scene)):
            items.append((str(path), f"{path.parent.name}/{path.name}", str(path), 'FILE_BLEND', i))
    except Exception:
        pass
    if not items:
        items.append(("NONE", "No unlinked files in the split folders", "", 'INFO', 0))
    _existing_items_cache[:] = items
    return _existing_items_cache


class NWO_OT_AddLinkedFile(bpy.types.Operator):
    bl_idname = "nwo.add_linked_file"
    bl_label = "Add Linked File"
    bl_description = "Creates a new, empty layer or BSP file and links it into this parent blend"
    bl_options = {"UNDO"}

    source: bpy.props.EnumProperty(
        name="Source",
        items=[('new', "New", "Create a new, empty file"),
               ('existing', "Existing", "Link a blend that already exists, e.g. one that was unlinked or made separately")],
    )
    kind: bpy.props.EnumProperty(name="Type", items=kind_items)
    existing: bpy.props.EnumProperty(name="File", items=existing_items)
    other_file: bpy.props.StringProperty(
        name="Other File", subtype='FILE_PATH',
        description="Any other blend to link (overrides the file list)",
    )
    name: bpy.props.StringProperty(name="Name")
    parent: bpy.props.EnumProperty(name="Put Inside", items=parent_items)
    add_references: bpy.props.BoolProperty(
        name="Add Reference Layers",
        description="Show the other files in the same folder in the new file as read-only, non-exported reference geometry",
        default=True,
    )
    open_after: bpy.props.BoolProperty(
        name="Open After Creating",
        description="Saves this file, then opens the new one",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return (bool(bpy.data.filepath)
                and utils.nwo_asset_type() in ('model', 'scenario', 'sky')
                and is_split_parent(context.scene))

    def invoke(self, context, _):
        self.name = ""
        self.other_file = ""
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.row().prop(self, "source", expand=True)
        if self.source == 'existing':
            layout.prop(self, "existing")
            layout.prop(self, "other_file")
            layout.prop(self, "parent")
            layout.prop(self, "open_after")
            layout.label(text="The file will be marked as a child of this blend", icon='INFO')
            if self.open_after:
                layout.label(text="This file will be saved first", icon='INFO')
            return
        layout.prop(self, "kind", expand=True)
        layout.prop(self, "name")
        if self.kind == 'layer':
            layout.prop(self, "parent")
        folder = split_folder(self.kind)
        n_siblings = len(sibling_layers(context.scene, folder))
        row = layout.row()
        row.enabled = n_siblings > 0
        row.prop(self, "add_references", text=f"Add Reference Layers ({n_siblings} files)")
        layout.prop(self, "open_after")
        name = utils.valid_filename(self.name.strip())
        if name:
            layout.label(text=f"{folder.name}/{name}.blend", icon='FILE_BLEND')
        if self.open_after:
            layout.label(text="This file will be saved first", icon='INFO')

    def execute(self, context):
        if self.source == 'existing':
            return self.execute_existing(context)
        name = self.name.strip()
        if not name:
            self.report({'WARNING'}, "Enter a name")
            return {'CANCELLED'}
        layer_label, bsp_label = kind_labels()
        label = layer_label if self.kind == 'layer' else bsp_label

        folder = split_folder(self.kind)
        path = folder / f"{utils.valid_filename(name)}.blend"
        if path.exists():
            self.report({'WARNING'}, f"{path.name} already exists in {folder.name}")
            return {'CANCELLED'}
        if any(c.name == name and c.library is None for c in bpy.data.collections):
            self.report({'WARNING'}, f"A collection named {name} already exists")
            return {'CANCELLED'}

        scene = context.scene
        # Where the new collection goes
        if self.kind == 'layer':
            target = scene.collection
            if self.parent and self.parent != ROOT:
                found = next((c for c in bpy.data.collections
                              if c.name == self.parent and c.library is None), None)
                if found is None:
                    self.report({'WARNING'}, f"Collection {self.parent} not found")
                    return {'CANCELLED'}
                target = found
        else:
            # Next to the existing BSP/region collections
            target = bsp_target(scene)

        folder.mkdir(parents=True, exist_ok=True)

        coll = bpy.data.collections.new(name)
        if self.kind == 'layer':
            coll.nwo.type = 'permutation'
            coll.nwo.permutation = utils.add_permutation(name)
        else:
            coll.nwo.type = 'region'
            coll.nwo.region = utils.add_region(name)

        # Write it out the same way File Split does
        temp_scene = scene.copy()
        for child in list(temp_scene.collection.children):
            temp_scene.collection.children.unlink(child)
        for ob in list(temp_scene.collection.objects):  # objects directly in the scene collection
            temp_scene.collection.objects.unlink(ob)
        temp_scene.collection.children.link(coll)
        temp_scene.nwo.is_child_asset = True
        temp_scene.nwo.parent_asset = utils.relative_path(bpy.data.filepath)

        ref_made = []
        n_refs = 0
        if self.add_references:
            siblings = sibling_layers(scene, folder)
            if siblings:
                ref, ref_made = build_reference_collection(siblings)
                temp_scene.collection.children.link(ref)
                n_refs = len(siblings)
        try:
            bpy.data.libraries.write(
                str(path),
                {temp_scene},
                path_remap='RELATIVE',
                compress=context.preferences.filepaths.use_file_compression,
            )
        finally:
            bpy.data.scenes.remove(temp_scene)
            for made in reversed(ref_made):
                bpy.data.collections.remove(made)
            bpy.data.collections.remove(coll)

        with bpy.data.libraries.load(str(path), link=True, relative=True) as (data_from, data_to):
            data_to.collections = [name]
        linked = data_to.collections[0] if data_to.collections else None
        if linked is None:
            self.report({'ERROR'}, f"Wrote {path.name} but could not link it back")
            return {'CANCELLED'}
        target.children.link(linked)

        where = "the scene" if target == scene.collection else target.name
        refs = f", with {n_refs} reference layer file(s)" if n_refs else ""
        if not self.open_after:
            self.report({'INFO'}, f"Added {label.lower()} {name} ({folder.name}/{path.name}) to {where}{refs}. Save this file to keep the link")
            return {"FINISHED"}

        self.report({'INFO'}, f"Added {label.lower()} {name} to {where}{refs}. Saved this file and opened {path.name}")
        bpy.ops.wm.save_mainfile(compress=context.preferences.filepaths.use_file_compression)
        bpy.ops.wm.open_mainfile(filepath=str(path))
        return {"FINISHED"}


    def layer_target(self, scene):
        if self.parent and self.parent != ROOT:
            found = next((c for c in bpy.data.collections
                          if c.name == self.parent and c.library is None), None)
            if found is not None:
                return found
        return scene.collection

    def execute_existing(self, context):
        scene = context.scene
        if self.other_file.strip():
            path = Path(bpy.path.abspath(self.other_file.strip()))
        elif self.existing and self.existing != "NONE":
            path = Path(self.existing)
        else:
            self.report({'WARNING'}, "Choose a file to link")
            return {'CANCELLED'}
        if path.suffix.lower() != ".blend" or not path.is_file():
            self.report({'WARNING'}, f"Not a blend file: {path}")
            return {'CANCELLED'}
        key = _norm(path)
        if key == _norm(bpy.data.filepath):
            self.report({'WARNING'}, "That is this file")
            return {'CANCELLED'}
        if key in linked_library_keys():
            self.report({'WARNING'}, f"{path.name} is already linked")
            return {'CANCELLED'}

        tops = link_existing(path)
        if not tops:
            for library in bpy.data.libraries:
                if _norm(bpy.path.abspath(library.filepath)) == key:
                    bpy.data.batch_remove([library])
                    break
            self.report({'WARNING'}, f"No BSP/layer collections found in {path.name}")
            return {'CANCELLED'}

        bsp_parent = bsp_target(scene)
        for coll in tops:
            if coll.nwo.type == 'region':
                target = bsp_parent
                utils.add_region(coll.nwo.region or coll.name)
            else:
                target = self.layer_target(scene)
                utils.add_permutation(coll.nwo.permutation or coll.name)
            if coll not in target.children.values():
                target.children.link(coll)

        try:
            previous, warnings = mark_as_child(path, scene)
        except Exception as error:
            self.report({'WARNING'}, f"Linked {path.name}, but could not mark it as a child of this file: {error}")
            return {"FINISHED"}

        names = ", ".join(c.name for c in tops)
        note = ""
        this_parent = utils.relative_path(bpy.data.filepath)
        if previous and previous != this_parent:
            note = f" (it was a child of {previous})"
        if warnings:
            note += f". Could not copy: {'; '.join(warnings)}"
        if not self.open_after:
            self.report({'INFO'}, f"Linked {names} from {path.name} and marked it as a child of this file{note}. Save this file to keep the link")
            return {"FINISHED"}
        self.report({'INFO'}, f"Linked {names} from {path.name}{note}. Saved this file and opened {path.name}")
        bpy.ops.wm.save_mainfile(compress=context.preferences.filepaths.use_file_compression)
        bpy.ops.wm.open_mainfile(filepath=str(path))
        return {"FINISHED"}


def split_libraries(scene) -> list:
    """The libraries this parent links its BSP/layer collections from."""
    libs = []
    for coll, _ in _walk_local(scene):
        if coll.library is not None and coll.nwo.type in LAYER_TYPES and coll.library not in libs:
            libs.append(coll.library)
    return libs


class NWO_OT_ReloadLinkedFiles(bpy.types.Operator):
    bl_idname = "nwo.reload_linked_files"
    bl_label = "Reload Linked Files"
    bl_description = "Reloads the linked layer and BSP files, e.g. after editing them or pulling other people's changes"

    @classmethod
    def poll(cls, context):
        return is_split_parent(context.scene)

    def execute(self, context):
        libs = split_libraries(context.scene)
        failed = []
        for library in libs:
            try:
                library.reload()
            except (RuntimeError, ReferenceError) as error:
                failed.append(f"{bpy.path.basename(library.filepath)} ({error})")
        if failed:
            self.report({'WARNING'}, f"Reloaded {len(libs) - len(failed)} of {len(libs)} linked files. Failed: {', '.join(failed)}")
        else:
            self.report({'INFO'}, f"Reloaded {len(libs)} linked file(s)")
        return {"FINISHED"}


classes = (NWO_OT_AddLinkedFile, NWO_OT_ReloadLinkedFiles)
