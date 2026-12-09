from array import array
import hashlib
import itertools
import multiprocessing
import os
from pathlib import Path
from subprocess import CalledProcessError
import threading
import time
import bpy

from .. import foundry_output, utils
from ..bitmap_usage import CLASSIC_GAMES, bitmap_import_command, image_bitmap_type
from ..bitmap_color_space import bitmap_color_space_id
from ..tags.backend import TagDocument

from ..icons import get_icon_id
from ..tags.bitmap import BitmapTag, matching_sequence_bitmap
from ..tags.bitmap_sequence_preview import ATLAS, EXPORT_SOURCE
from ..tools.export_bitmaps import save_image_as, bitmap_export_image, export_bitmap, has_export_pixels, BitmapImportBatch
from ..tools.water_bitmap import is_water_array
from ..tools.material_conversion import ERROR_KEY, detect_game
from ..tools.shader_nodes import connected_nodes
from ..tools.shader_builder import build_shader, validate_material_for_shader_build


def bitmap_duplicate_key(image, data_dir, bitmaps_data_dir):
    """Identify unchanged file images that would produce the same bitmap.

    Blender's numeric name suffixes only identify datablocks, not their pixels.
    Keep uncertain sources and deliberately different destinations separate.
    """
    if (image.source != 'FILE' or image.is_dirty or image.packed_file
            or image.nwo.reexport_tiff or is_water_array(image) or image.get('foundry_channel_conversion')
            or image.get('foundry_cubemap_source') or image.get('foundry_cubemap_export')):
        return None
    source = image.filepath_from_user()
    if not source:
        return None
    try:
        source = Path(source).resolve(strict=True)
        if not source.is_file():
            return None
        data_dir = Path(data_dir).resolve()
        cached = Path(data_dir, image.nwo.filepath)
        if source.suffix.lower() in {'.tif', '.tiff'} and source.is_relative_to(data_dir):
            destination = source
        elif cached.suffix.lower() in {'.tif', '.tiff'} and cached.is_file():
            destination = cached.resolve()
        else:
            name = utils.valid_image_name(image.name) + ('.tiff' if '.tiff' in image.name else '.tif')
            destination = (Path(bitmaps_data_dir) / name).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return (os.path.normcase(str(source)), os.path.normcase(str(destination)),
            image_bitmap_type(image), image.nwo.bitmap_shape,
            image.colorspace_settings.name, bitmap_color_space_id(image),
            image.alpha_mode, image.is_float, tuple(image.size))


def bitmap_pixel_digest(image, cache):
    """Compare complete pixel buffers only when source/destination/settings match."""
    if image not in cache:
        try:
            if not has_export_pixels(image) or not len(image.pixels):
                return None
            pixels = array('f', [0.0]) * len(image.pixels)
            image.pixels.foreach_get(pixels)
            cache[image] = hashlib.sha256(pixels).digest()
        except (RuntimeError, ValueError):
            return None
    return cache[image]


class NWO_FarmShaders(bpy.types.Operator):
    bl_label = "Shader Farm"
    bl_idname = "nwo.shader_farm"
    bl_description = "Builds shader/material tags for all valid blender materials. Will export all necessary bitmaps"

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid()

    def farm_type_items(self, context):
        tag_type = "Materials" if utils.is_corinth(context) else "Shaders"
        items = [
            ("both", f"{tag_type} & Bitmaps", ""),
            ("shaders", f"{tag_type}", ""),
            ("bitmaps", "Bitmaps", ""),
        ]

        return items

    farm_type : bpy.props.EnumProperty(
        name="Type",
        items=farm_type_items,
    )

    shaders_scope : bpy.props.EnumProperty(
        name="Shaders",
        items=[
            ("all", "All", ""),
            ("new", "New Only", ""),
            ("update", "Update Only", ""),
        ]
    )

    bitmaps_scope : bpy.props.EnumProperty(
        name="Bitmaps",
        items=[
            ("all", "All", ""),
            ("new", "New Only", ""),
            ("update", "Update Only", ""),
        ]
    )

    link_shaders : bpy.props.BoolProperty(
        name="Build Shaders from Blender Nodes",
        description="Build shader/material tags using Blender material node trees. If disabled, the farm will instead create empty shader/material tags",
        default=True,
    )
    link_bitmaps : bpy.props.BoolProperty(
        name="Re-Export Existing TIFFs",
        description="Build Shader/Material tags using Blender Material nodes",
        default=False,
    )

    all_bitmaps : bpy.props.BoolProperty(
        name="Include All Blender Scene Images",
        description="Includes all blender scene images in scope even if they are not present in any material nodes"
    )

    def update_default_material_shader(self, context):
        self["default_material_shader"] = utils.clean_tag_path(self["default_material_shader"]).strip('"')
        
    def get_default_material_shader(self):
        from ..tools.shader_builder import material_shader_path
        return material_shader_path
            
    def set_default_material_shader(self, value):
        from ..tools import shader_builder
        shader_builder.material_shader_path = value
        self['default_material_shader'] = value

    default_material_shader : bpy.props.StringProperty(
        name="Material Shader",
        description="Path to the material shader to use for all materials (does not overwrite custom node group defined material shaders)",
        update=update_default_material_shader,
        get=get_default_material_shader,
        set=set_default_material_shader,
    )
    
    def invoke(self, context: bpy.types.Context, _):
        return context.window_manager.invoke_props_dialog(self, width=800)

    def execute(self, context):
        corinth = utils.is_corinth(context)
        tag_type = 'Material' if corinth else 'Shader'
        utils.clear_output()
        scene_nwo_export = utils.get_export_props()
        if scene_nwo_export.show_output:
            utils.show_output()
        return foundry_output.OutputOperation(f"{tag_type} Farm").run(self._farm, corinth, tag_type)

    def _farm(self, corinth, tag_type):
        with utils.ExportManager():
            self.corinth = corinth
            self.game = utils.get_game()
            self.bitmap_errors = []
            self.thread_max = multiprocessing.cpu_count()
            self.running_check = 0
            self.bitmap_processes = 0
            self.exported_bitmaps = []
            shaders = {}
            shaders['new'] = []
            shaders['update'] = []
            bitmaps = {}
            bitmaps['new'] = []
            bitmaps['update'] = []
            self.tags_dir = utils.get_tags_path()
            self.data_dir = utils.get_data_path()
            self.asset_path = utils.get_asset_path()
            blend_asset_path = utils.asset_path_from_blend_location()
            foundry_output.operation_stage("Finding materials and bitmaps", 0.0, 0.08)

            export_title = f"►►► {tag_type.upper()} FARM ◄◄◄"

            print(export_title)
            shader_names = set()
            for mat in bpy.data.materials:
                # Check if material is library linked
                if mat.name != mat.name_full: continue
                mat_nwo = mat.nwo
                # Skip if either declared as not a shader or is a grease pencil material
                if not mat_nwo.RenderMaterial: continue
                s_name = utils.get_shader_name(mat)
                if s_name in shader_names:
                    continue
                shader_names.add(s_name)
                # A failed conversion can still point at a same-named tag in the source kit.
                pending = self.farm_type != 'bitmaps' and mat.get(ERROR_KEY) and detect_game(mat) != self.game
                if not pending and mat_nwo.shader_path and Path(self.tags_dir, mat_nwo.shader_path).exists():
                    if mat_nwo.uses_blender_nodes:
                        shaders['update'].append(mat)
                else:
                    shaders['new'].append(mat)

            if self.shaders_scope == 'all':
                valid_shaders = shaders['new'] + shaders['update']
            elif self.shaders_scope == "new":
                valid_shaders = shaders['new']
            else:
                valid_shaders = shaders['update']
            total_shaders = len(valid_shaders)
            skipped_shaders = 0
            if self.farm_type != 'bitmaps':
                prepared = []
                for material in valid_shaders:
                    try:
                        validate_material_for_shader_build(material, self.game)
                    except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                        utils.print_warning(f"Skipping {tag_type.lower()} {material.name}: {error}")
                        skipped_shaders += 1
                        continue
                    prepared.append(material)
                valid_shaders = prepared

            # Apply scope before looking for duplicates: an unused image must
            # never cause a material's only texture to be skipped.
            material_images = set()
            if not self.all_bitmaps:
                for material in valid_shaders:
                    tree = material.node_tree
                    if tree is None:
                        continue
                    # Approximate conversions can retain the original graph disconnected.
                    nodes = connected_nodes(tree) if material.get('foundry_material_target_game') else tree.nodes
                    material_images.update(node.image.get(EXPORT_SOURCE, node.image)
                                           if node.image.get(ATLAS) else node.image
                                           for node in nodes if getattr(node, 'image', None))
            for image in bpy.data.images:
                if image.get('foundry_preview_mip') or image.get(ATLAS):
                    continue
                if image.name != image.name_full:
                    continue
                if not self.all_bitmaps and image not in material_images:
                    continue
                if matching_sequence_bitmap(image):
                    continue
                bitmap = image.nwo
                bitmap_path = utils.dot_partition(bitmap.filepath) + '.bitmap'
                if not Path(self.tags_dir, bitmap_path).exists() and Path(image.filepath_from_user()).is_relative_to(self.data_dir):
                    bitmap_path = str(Path(image.filepath_from_user()).relative_to(self.data_dir).with_suffix('.bitmap'))
                if Path(self.tags_dir, bitmap_path).exists():
                    if image.nwo.export:
                        bitmaps['update'].append(image)
                else:
                    bitmaps['new'].append(image)

            if self.bitmaps_scope == 'all':
                valid_bitmaps = bitmaps['new'] + bitmaps['update']
            elif self.bitmaps_scope == "new":
                valid_bitmaps = bitmaps['new']
            else:
                valid_bitmaps = bitmaps['update']

            import_batch = BitmapImportBatch(self.game) if self.game in CLASSIC_GAMES else None
            prepared_bitmap_paths = set()
            bitmap_end = 0.55 if self.farm_type == "both" else 0.98
            if self.farm_type == "both" or self.farm_type == "bitmaps":
                bitmap_sources_end = 0.40 if self.farm_type == "both" else 0.75
                foundry_output.operation_stage("Exporting bitmap sources", 0.08, bitmap_sources_end)
                # Create a bitmap folder in the asset directory
                if self.asset_path:
                    self.bitmaps_data_dir = os.path.join(self.data_dir, self.asset_path, "bitmaps")
                elif blend_asset_path:
                    self.bitmaps_data_dir = os.path.join(blend_asset_path, 'bitmaps')
                else:
                    self.bitmaps_data_dir = Path(self.data_dir, "bitmaps")
                    
                print("\nStarting Bitmap Export")
                print(
                    "-----------------------------------------------------------------------\n"
                )
                bitmap_count = len(valid_bitmaps)
                print(f"{bitmap_count} bitmaps in scope")
                print(f"Bitmaps Directory = {utils.relative_path(self.bitmaps_data_dir)}\n")
                skipped_bitmaps = 0
                reused_bitmaps = 0
                exported_images = {}
                pixel_digests = {}
                for idx, bitmap in enumerate(valid_bitmaps):
                    foundry_output.operation_progress(idx, bitmap_count)
                    try:
                        bitmap = bitmap_export_image(bitmap)
                        duplicate_key = bitmap_duplicate_key(bitmap, self.data_dir, self.bitmaps_data_dir)
                        previous = exported_images.get(duplicate_key) if duplicate_key is not None else None
                        if previous is not None:
                            digest = bitmap_pixel_digest(bitmap, pixel_digests)
                            if digest is not None and digest == bitmap_pixel_digest(previous, pixel_digests):
                                bitmap.nwo.filepath = previous.nwo.filepath
                                bitmap.nwo.source_name = previous.nwo.source_name
                                print(f"{bitmap.name} matches the source, pixels and export settings of "
                                      f"{previous.name}; reusing its bitmap")
                                reused_bitmaps += 1
                                continue
                        if (self.game in CLASSIC_GAMES or bitmap.get('foundry_channel_conversion')
                                or bitmap.get('foundry_cubemap_export') or is_water_array(bitmap)):
                            # Blender image access stays on this thread.
                            path = export_bitmap(bitmap, bitmaps_data_dir=self.bitmaps_data_dir,
                                                 import_batch=import_batch)
                            if path:
                                prepared_bitmap_paths.add(str(path))
                                if import_batch is None:
                                    self.exported_bitmaps.append(str(path))
                                if duplicate_key is not None:
                                    exported_images[duplicate_key] = bitmap
                            else:
                                skipped_bitmaps += 1
                            continue
                        tiff_path = self.export_tiff_if_needed(bitmap)
                        if tiff_path:
                            self.thread_bitmap_export(bitmap)
                            if duplicate_key is not None:
                                exported_images[duplicate_key] = bitmap
                        else:
                            skipped_bitmaps += 1
                    except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                        utils.print_warning(f"Skipping bitmap {bitmap.name}: {error}")
                        skipped_bitmaps += 1
                        continue
                foundry_output.operation_stage("Reimporting source TIFFs", bitmap_sources_end, bitmap_end)
                if import_batch is not None and self.farm_type == 'bitmaps':
                    completed, errors = import_batch.compile()
                    self.exported_bitmaps.extend(str(path) for path in completed)
                    skipped_bitmaps += len(errors)
                    for image, error in errors:
                        name = image.name if image is not None else 'generated base map'
                        utils.print_warning(f"Skipping bitmap {name}: {error}")
                # Wait for Bitmap export to finish
                print("")
                job = "Reimporting Source Tiffs"
                spinner = itertools.cycle(["|", "/", "—", "\\"])
                total_p = self.bitmap_processes
                while self.running_check:
                    completed_count = total_p - self.running_check
                    foundry_output.operation_progress(completed_count, total_p)
                    utils.update_job_count(job, next(spinner), completed_count, total_p)
                    time.sleep(0.1)
                utils.update_job_count(job, "", total_p, total_p)
                skipped_bitmaps += len(self.bitmap_errors)
                for error in self.bitmap_errors:
                    utils.print_warning(error)
                if import_batch is None or self.farm_type == 'bitmaps':
                    self.report({'INFO'}, f"Exported {bitmap_count - skipped_bitmaps - reused_bitmaps} Bitmaps")
                    if skipped_bitmaps:
                        self.report({'WARNING'}, f"Skipped {skipped_bitmaps} Bitmaps; see Foundry Output for details")

            if self.farm_type == "both" or self.farm_type == "shaders":
                print(f"\nStarting {tag_type}s Export")
                print(
                    "-----------------------------------------------------------------------\n"
                )
                if self.asset_path:
                    shaders_dir = os.path.join(self.asset_path, "materials" if self.corinth else 'shaders')
                elif blend_asset_path:
                    shaders_dir = os.path.join(blend_asset_path, "materials" if self.corinth else 'shaders')
                else:
                    shaders_dir = "materials" if self.corinth else 'shaders'
                shader_count = len(valid_shaders)
                shader_start = bitmap_end if self.farm_type == "both" else 0.08
                foundry_output.operation_stage(f"Exporting {tag_type.lower()}s", shader_start, 0.9)
                print(f"{shader_count}{tag_type}s in Scope")
                print(f"{tag_type}s Directory = {shaders_dir}\n")
                job = f"Exporting {tag_type}s"
                # Share the bitmap-stage batch so images discovered while
                # writing shaders do not cause a second import of that folder.
                shader_bitmap_batch = import_batch
                for idx, shader in enumerate(valid_shaders):
                    foundry_output.operation_progress(idx, shader_count)
                    utils.update_progress(job, idx / shader_count)
                    shader.nwo.uses_blender_nodes = self.link_shaders
                    if self.default_material_shader and Path(self.tags_dir, self.default_material_shader).exists():
                        shader.nwo.material_shader = self.default_material_shader
                    try:
                        result = build_shader(shader, self.corinth, shaders_dir,
                                              bitmap_import_batch=shader_bitmap_batch)
                    except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                        utils.print_warning(f"Skipping {tag_type.lower()} {shader.name}: {error}")
                        skipped_shaders += 1
                        continue
                    if result == {'CANCELLED'}:
                        skipped_shaders += 1
                if shader_bitmap_batch is not None:
                    foundry_output.operation_stage("Compiling referenced bitmaps", 0.9, 0.98)
                    completed, errors = shader_bitmap_batch.compile()
                    self.exported_bitmaps.extend(str(path) for path in completed)
                    if self.farm_type == 'both':
                        for image, error in errors:
                            name = image.name if image is not None else 'generated base map'
                            utils.print_warning(f"Skipping bitmap {name}: {error}")
                            if str(Path(image.nwo.filepath).with_suffix('.bitmap')) in prepared_bitmap_paths:
                                skipped_bitmaps += 1
                        self.report({'INFO'}, f"Exported {bitmap_count - skipped_bitmaps - reused_bitmaps} Bitmaps")
                        if errors or skipped_bitmaps:
                            self.report({'WARNING'}, 'Some bitmaps failed; see Foundry Output for details')
                    elif errors:
                        raise RuntimeError('; '.join(str(error) for _, error in errors))
                utils.update_progress(job, 1)
                self.report({'INFO'}, f"Exported {total_shaders - skipped_shaders} {tag_type}s")
                if skipped_shaders:
                    self.report({'WARNING'}, f"Skipped {skipped_shaders} {tag_type}s; see Foundry Output for details")

            self.report({'INFO'}, "Farm Complete")
        
        return {'FINISHED'}
    
    def export_tiff_if_needed(self, image):
        valid_name = utils.valid_image_name(image.name) + ".tif"
        if ".tiff" in image.name:
            valid_name += 'f'
        image.nwo.source_name = valid_name
        user_path = Path(image.filepath_from_user())
        user_path_contains_data_dir = user_path.is_relative_to(self.data_dir)
            
        if (user_path.suffix.lower() in {'.tif', '.tiff'} and user_path_contains_data_dir
                and user_path.is_file() and not image.packed_file):
            image.nwo.filepath = utils.relative_path(user_path)
            if image.nwo.reexport_tiff or image.packed_file:
                if has_export_pixels(image):
                    image.nwo.filepath = save_image_as(image, user_path.parent, tiff_name=image.nwo.source_name)
                else:
                    utils.print_warning(f"{image.name} has no data. Cannot export Tif")
                    return ''

        elif Path(image.nwo.filepath.lower()).suffix in {".tif", ".tiff"} and Path(self.data_dir, image.nwo.filepath).exists():
            if image.nwo.reexport_tiff or image.packed_file:
                if has_export_pixels(image):
                    image.nwo.filepath = save_image_as(image, Path(self.data_dir, image.nwo.filepath).parent, tiff_name=image.nwo.source_name)
                else:
                    utils.print_warning(f"{image.name} has no data. Cannot export Tif")
                    return ''
        else:
            if has_export_pixels(image):
                image.nwo.filepath = save_image_as(image, self.bitmaps_data_dir, tiff_name=image.nwo.source_name)
            else:
                utils.print_warning(f"{image.name} has no data. Cannot export Tif")
                return ''
                
        if image.nwo.filepath and Path(self.data_dir, image.nwo.filepath).is_file():
            return image.nwo.filepath
        return ""
    
    def thread_bitmap_export(self, image):
        user_path = image.filepath_from_user()
        if user_path and Path(user_path).is_relative_to(Path(self.data_dir)):
            bitmap_path = str(Path(user_path).relative_to(Path(self.data_dir)).with_suffix('.bitmap'))
            if not Path(self.tags_dir, bitmap_path).exists():
                bitmap_path = ''
        else:
            bitmap_path = str(Path(image.nwo.filepath).with_suffix(".bitmap"))
            if not Path(self.tags_dir, bitmap_path).exists():
                bitmap_path = ''
            
        if Path(self.tags_dir, bitmap_path).exists():
            job = f"-- Updated Tag:"
        else:
            job = f"-- Created Tag:"

        if not bitmap_path or bitmap_path not in self.exported_bitmaps:
            path_no_ext = str(Path(image.nwo.filepath).with_suffix(""))
            bitmap_path = path_no_ext + '.bitmap'
            with BitmapTag(path=bitmap_path) as bitmap:
                bitmap.new_bitmap(Path(path_no_ext).name, image_bitmap_type(image), bitmap_color_space_id(image))
                
            self.exported_bitmaps.append(bitmap_path)
            print(f"{job} {bitmap_path}")
            while self.running_check > self.thread_max * 2:
                time.sleep(0.1)

            # Resolve project/UI settings before entering a worker thread.
            runner = utils.prepare_tool(bitmap_import_command(path_no_ext, self.game), False, True)
            self.running_check += 1
            self.bitmap_processes += 1
            thread = threading.Thread(target=self.export_bitmap, args=(path_no_ext, runner))
            thread.start()
            self.first_bitmap = False

    def export_bitmap(self, bitmap_path, runner):
        try:
            runner()
            with TagDocument(bitmap_path + '.bitmap', tags_root=self.tags_dir,
                             game=self.game, must_exist=True) as bitmap:
                if not len(bitmap.block(bitmap.tag.root(), 'bitmaps')):
                    raise RuntimeError(f'{bitmap_path}: bitmap compiler produced no pixels')
        except Exception as error:
            self.bitmap_errors.append(str(error))
        finally:
            self.running_check -= 1
        
    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        tag_type = "Material" if utils.is_corinth(context) else "Shader"
        col = layout.column()
        col.prop(self, "farm_type", text="Type")
        col.separator()
        if self.farm_type in ("both", "shaders"):
            col.prop(self, "shaders_scope", text=f"{tag_type}s Scope")
            if utils.is_corinth(context):
                row = col.row(align=True)
                row.prop(self, "default_material_shader", text="Material Shader (Optional)", icon_value=get_icon_id('tags'))
                row.operator("nwo.get_material_shaders", text="", icon="VIEWZOOM").batch_panel = True                
            col.prop(self, "link_shaders", text="Build Shaders from Blender Nodes")
            col.separator()
        if self.farm_type in ("both", "bitmaps"):
            col.prop(self, "bitmaps_scope", text="Bitmaps Scope")
            # col.prop(self, "link_bitmaps")
            col.prop(self, "all_bitmaps", text="Include All Blender File Images")


