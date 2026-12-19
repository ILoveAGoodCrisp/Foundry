

import os
import re
from subprocess import CalledProcessError
from pathlib import Path
import bpy
from mathutils import Color
from ..tags.bitmap import BitmapTag, matching_sequence_bitmap
from ..bitmap_color_space import DATA, SRGB, SRGB_IDS, bitmap_color_space_id
from ..bitmap_usage import CLASSIC_GAMES, H1_BITMAP_PACKING, bitmap_import_command, image_bitmap_type
from .bitmap_tiff import rgba_tiff_bytes, write_image_tiff, write_float_image_tiff, write_cube_tiff
from .water_bitmap import is_water_array, write_water_plate, configure_water_array, finish_water_array

import logging

from .. import utils

logging.basicConfig(level=logging.ERROR)
BITMAP_EXPORT_VERSION = 3

def recursive_image_search(tree_owner, images: set):
    from ..tags.bitmap_sequence_preview import ATLAS, EXPORT_SOURCE
    nodes = tree_owner.node_tree.nodes
    for n in nodes:
        if getattr(n, "image", 0):
            if not n.image.get('foundry_preview_mip'):
                images.add(n.image[EXPORT_SOURCE] if n.image.get(ATLAS) else n.image)
        elif n.type == 'GROUP':
            recursive_image_search(n, images)

class NWO_OT_ReloadImages(bpy.types.Operator):
    bl_idname = "nwo.reload_images"
    bl_label = "Reload Images"
    bl_description = "Reloads all images if they has been changed externally (e.g. edited in Photoshop)"
    
    @classmethod
    def poll(cls, context):
        ob = context.object
        if ob is None:
            return False
        
        return ob.active_material
    
    def execute(self, context):
        from ..tags.bitmap_sequence_preview import reload_material_atlases
        material = context.object.active_material
        images = set()
        recursive_image_search(material, images)
        for im in images:
            im.reload()
        reload_material_atlases(material)
            
        self.report({'INFO'}, f"Reloaded {len(images)} images")    
        
        return {'FINISHED'}
        

class NWO_ExportBitmapsSingle(bpy.types.Operator):
    bl_idname = "nwo.export_bitmaps_single"
    bl_label = "Export Bitmap"
    
    @classmethod
    def poll(cls, context):
        ob = context.object
        if ob is None:
            return False
        
        mat = ob.active_material
        
        if mat is None:
            return False
        
        return mat.nwo.active_image and utils.current_project_valid()

    def execute(self, context):
        image = context.object.active_material.nwo.active_image
        try:
            if export_bitmap(image, self.report) is None:
                return {'CANCELLED'}
        except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}

def bitmap_export_image(image):
    """Resolve private previews to their authored, exportable image source."""
    # Source-built material previews sample raw pixels and perform their own
    # gamma conversion. Export their authored image with its original colour
    # space, rather than the private Non-Color view used by the preview.
    authored = image.get('foundry_bitmap_export_source')
    if isinstance(authored, bpy.types.Image) and authored != image:
        image = authored
    source = image.get('foundry_cubemap_source')
    candidates = [Path(source)] if source else []
    preview = False
    paths = [Path(image.filepath_from_user())]
    if image.nwo.filepath:
        paths.append(Path(utils.get_data_path(), image.nwo.filepath))
    for path in paths:
        match = re.fullmatch(r'(.+)_equirectangular(_\d{5})?', path.stem, re.IGNORECASE)
        if not match:
            continue
        preview = True
        stem, frame = match.groups()
        raw = path.with_name(stem + path.suffix)
        if frame:
            raw = raw.with_suffix('') / (stem + frame + path.suffix)
        candidates.extend((raw, raw.with_suffix('.tiff'), raw.with_suffix('.tif')))
    if not source and not preview:
        return image
    raw_path = next((p for p in candidates if p.is_file()), None)
    if raw_path is None:
        raise RuntimeError(f'{image.name}: original cubemap TIFF is missing; reimport its source bitmap before exporting')
    cube = bpy.data.images.load(str(raw_path), check_existing=True)
    cube.colorspace_settings.name = image.colorspace_settings.name
    cube.alpha_mode = 'CHANNEL_PACKED'
    if utils.get_game() in CLASSIC_GAMES:
        cube.nwo.bitmap_type = 'usage:default'
        cube.nwo.bitmap_shape = 'cube'
    else:
        cube.nwo.bitmap_type = 'Cube Map (Reflection Map)'
    if cube.get('foundry_bitmap_export_root') != str(utils.get_data_path()):
        cube.nwo.filepath = ''
    cube['foundry_cubemap_export'] = True
    return cube


def bitmap_needs_rebuild(image):
    if is_water_array(image) and utils.get_game() in {'halo3', 'halo3odst', 'reach'}:
        if image.get('foundry_water_tag') == str(Path(utils.get_tags_path(), image.get('foundry_source_bitmap_path', ''))):
            return False
        return image.get('foundry_water_export_root') != str(utils.get_data_path())
    # Rebuild tags made by the old Deflate/preview export, even if they exist.
    return bool(image.get('foundry_channel_conversion') or image.get('foundry_cubemap_export')
                or (image.source == 'GENERATED' and image.is_float)) and (
        image.get('foundry_bitmap_export_version') != BITMAP_EXPORT_VERSION or
        image.get('foundry_bitmap_export_root') != str(utils.get_data_path()))


def validate_bitmap_export(image, bitmap_path):
    # Some versions of Tool return success after a failed TIFF decode.
    with BitmapTag(path=bitmap_path) as bitmap:
        if not (bitmap.has_bitmap_data() if image is not None else len(bitmap.block_bitmaps)):
            raise RuntimeError(f'{bitmap_path}: bitmap compiler produced no pixels')
        if image is None:
            return
        converted = bool(image.get('foundry_channel_conversion'))
        if converted or image.get('foundry_cubemap_export'):
            if converted:
                first = bitmap.block_bitmaps[0]
                actual = tuple(bitmap._select_int(first, field) for field in ('width', 'height'))
                # DXT5's smallest block is 4x4; older constant maps can be 1x1.
                expected = tuple(max(4, dimension) for dimension in image.size)
                if actual not in (tuple(image.size), expected):
                    raise RuntimeError(f'{image.name}: compiled bitmap is {actual}, expected {tuple(image.size)}')
            elif not bitmap.is_cubemap:
                raise RuntimeError(f'{image.name}: bitmap compiler did not produce a cubemap')
        if converted or image.get('foundry_cubemap_export') or (image.source == 'GENERATED' and image.is_float):
            image['foundry_bitmap_export_version'] = BITMAP_EXPORT_VERSION
            image['foundry_bitmap_export_root'] = str(utils.get_data_path())


def export_solid_albedo(color, import_batch):
    """Compile a reusable 4x4 color plate for a classic shader's base map."""
    game = import_batch.game
    rgb = (Color(color[:3]).from_scene_linear_to_srgb() if game == 'halo1' else
           tuple(max(0., channel) ** (1 / 2.2) for channel in color[:3]))
    rgb = bytes(round(max(0., min(1., channel)) * 255) for channel in rgb)
    encoded = rgba_tiff_bytes(4, 4, (rgb + b'\xff') * 16)
    asset = Path(utils.get_asset_path(), 'bitmaps')
    data = Path(utils.get_data_path())
    tags = Path(utils.get_tags_path())
    stem = 'foundry_solid_' + rgb.hex()
    path = asset / stem
    index = 1
    while True:
        source = data / path.with_suffix('.tif')
        tag_path = path.with_suffix('.bitmap')
        if source.is_file() and source.read_bytes() == encoded:
            break
        if not source.exists() and not (tags / tag_path).exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(encoded)
            break
        index += 1
        path = asset / f'{stem}_{index}'
    with BitmapTag(tag_path) as tag:
        if not len(tag.block_bitmaps):
            tag.new_bitmap(source.stem, 'Diffuse Map', SRGB)
            import_batch.add(None, tag_path)
    return tag_path


class BitmapImportBatch:
    """Compile each classic source folder once, then validate every image."""

    def __init__(self, game):
        if game not in CLASSIC_GAMES:
            raise ValueError('Folder bitmap batches are only supported for H1/H2')
        self.game = game
        self.folders = {}

    def add(self, image, bitmap_path):
        path = Path(bitmap_path)
        # Windows paths are case insensitive, including alternate spellings
        # retained by images loaded from the same source folder.
        key = os.path.normcase(os.path.normpath(str(path.parent)))
        self.folders.setdefault(key, []).append((image, path))

    def compile(self):
        completed, errors = [], []
        folders, self.folders = self.folders, {}
        for entries in folders.values():
            try:
                utils.run_tool(bitmap_import_command(entries[0][1], self.game),
                               False, False, force_tool=self.game == 'halo1')
            except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                errors.extend((image, error) for image, _ in entries)
                continue
            for image, path in entries:
                try:
                    validate_bitmap_export(image, path)
                    completed.append(path)
                except (RuntimeError, ValueError, OSError, CalledProcessError) as error:
                    errors.append((image, error))
        return completed, errors


def has_export_pixels(image):
    # Blender lazily loads imported files when their dimensions are requested.
    return image.source == 'SEQUENCE' or image.has_data or min(image.size) > 0


def export_bitmap(image: bpy.types.Image, report=None, *, bitmaps_data_dir=None, import_batch=None):
    from ..tags.bitmap_sequence_preview import ATLAS
    if image.get('foundry_preview_mip'):
        raise ValueError('Detail mip previews cannot be exported; use the original bitmap image')
    if import_batch is not None and import_batch.game != utils.get_game():
        raise ValueError('Bitmap import batch belongs to a different game')
    atlas = image.get(ATLAS)
    image = bitmap_export_image(image)
    if atlas and (reference := matching_sequence_bitmap(image)):
        return reference
    data_dir = utils.get_data_path()
    asset_path = utils.get_asset_path()
    
    if image.name != image.name_full:
        utils.print_tool_message("Image is linked, skipping")
        return
    
    user_path = Path(image.filepath_from_user())
    user_path_contains_data_dir = user_path.is_relative_to(data_dir)
            
    # Create a bitmap folder in the asset directory
    bitmaps_data_dir = Path(bitmaps_data_dir) if bitmaps_data_dir else Path(data_dir, asset_path, "bitmaps")
        # get a list of textures associated with this material
    # export the texture as a tiff to the asset bitmaps folder
    valid_name = utils.valid_image_name(image.name) + ".tif"
    if ".tiff" in image.name:
        valid_name += 'f'
        
    image.nwo.source_name = valid_name
    
    water = is_water_array(image) and utils.get_game() in {'halo3', 'halo3odst', 'reach'}
    if water:
        destination, water_pixels = write_water_plate(image, bitmaps_data_dir)
        image.nwo.filepath = utils.relative_path(destination)
        image.nwo.source_name = destination.name
    elif image.get('foundry_cubemap_export'):
        # Tool's cube slicer uses a different face arrangement from extracted
        # DX crosses. Keep the source intact and write a lossless target plate.
        bitmaps_data_dir.mkdir(parents=True, exist_ok=True)
        destination = bitmaps_data_dir / (user_path.stem + '_cube.tif')
        write_cube_tiff(image, destination, classic=utils.get_game() in CLASSIC_GAMES)
        image.nwo.filepath = utils.relative_path(destination)
        image.nwo.source_name = destination.name
    elif (user_path.suffix.lower() in {'.tif', '.tiff'} and user_path_contains_data_dir
          and user_path.is_file() and not image.packed_file):
        logging.log(logging.DEBUG, f"Image is TIFF and has user path and user path starts with {data_dir} and {user_path} exists")
        image.nwo.filepath = utils.relative_path(user_path)
        if image.nwo.reexport_tiff or image.packed_file:
            if has_export_pixels(image):
                image.nwo.filepath = save_image_as(image, user_path.parent, tiff_name=image.nwo.source_name)
            else:
                utils.print_warning(f"{image.name} has no data. Cannot export Tif")
                if report:
                    report({'ERROR'}, f"{image.name} has no data. Cannot export Tif")
                return

    elif Path(image.nwo.filepath.lower()).suffix in {".tif", ".tiff"} and Path(data_dir, image.nwo.filepath).exists():
        logging.log(logging.DEBUG, f"Image has nwo filepath and {Path(data_dir, image.nwo.filepath)} exists")
        # Generated float images own their TIFF, including exports from older versions.
        if (image.nwo.reexport_tiff or image.packed_file or
                (image.source == 'GENERATED' and image.is_float)):
            if has_export_pixels(image):
                image.nwo.filepath = save_image_as(image, Path(data_dir, image.nwo.filepath).parent, tiff_name=image.nwo.source_name)
            else:
                utils.print_warning(f"{image.name} has no data. Cannot export Tif")
                if report:
                    report({'ERROR'}, f"{image.name} has no data. Cannot export Tif")
                return
    else:
        logging.log(logging.DEBUG, "We hit the else...")
        if has_export_pixels(image):
            image.nwo.filepath = save_image_as(image, bitmaps_data_dir, tiff_name=image.nwo.source_name)
            logging.log(logging.DEBUG, f"nwo filepath: {image.nwo.filepath}")
        else:
            utils.print_warning(f"{image.name} has no data. Cannot export Tif")
            if report:
                report({'ERROR'}, f"{image.name} has no data. Cannot export Tif")
            return
            
    nwo_path = Path(image.nwo.filepath)
    if image.nwo.filepath and Path(data_dir, image.nwo.filepath).exists():
        converted = bool(image.get('foundry_channel_conversion'))
        if converted:
            # Also repair generated TIFFs retained in an older .blend file.
            write_image_tiff(image, Path(data_dir, image.nwo.filepath))
            if image.source == 'GENERATED':
                image.filepath_raw = str(Path(data_dir, image.nwo.filepath))
                image.source = 'FILE'
                image.reload()
        path_no_ext = nwo_path.with_suffix("")
        bitmap_path = nwo_path.with_suffix(".bitmap")
        with BitmapTag(path=bitmap_path) as bitmap:
            if water:
                configure_water_array(bitmap, image)
            else:
                bitmap.new_bitmap(nwo_path.stem, image_bitmap_type(image), bitmap_color_space_id(image),
                                  preserve_size=converted or bool(image.get('foundry_cubemap_export')),
                                  bitmap_shape=image.nwo.bitmap_shape, halo1_packing=image.get(H1_BITMAP_PACKING))
            # Classic bitmap defaults initialize fade settings; imported author
            # metadata must follow those defaults on the first export.
            from ..tags.imported_templates import initialize_document
            initialize_document(image, bitmap, "bitmap")

        if import_batch is not None:
            import_batch.add(image, bitmap_path)
            return bitmap_path
        game = utils.get_game()
        # H1 ships tool.exe only, regardless of the global Tool Fast preference.
        utils.run_tool(bitmap_import_command(path_no_ext, game), False, False,
                       force_tool=game == 'halo1')
        validate_bitmap_export(image, bitmap_path)
        if water:
            with BitmapTag(path=bitmap_path, tag_must_exist=True) as bitmap:
                finish_water_array(bitmap, image, water_pixels)
            image['foundry_water_export_root'] = str(data_dir)
    else:
        if report:
            report({'ERROR'}, f"{image.name} has no data filepath. Cannot build bitmap")
            utils.print_error(f"{image.name} has no data filepath. Cannot build bitmap")
            return
        utils.print_error(f"{image.name} has no data filepath. Cannot build bitmap")
        return

    if report is not None:
        report({"INFO"}, "Bitmap Export Complete")
    return bitmap_path
                
def save_image_as(image, dir, tiff_name=""):
    dir = Path(dir)
    data_dir = Path(utils.get_data_path())
    if not dir.is_absolute():
        return ""
    temp_scene = None
    sequence_frame = None
    try:
        if image.source == 'SEQUENCE':
            # save_render uses its own ImageUser, which can select a missing
            # frame zero. Export the sequence's explicit source frame instead.
            sequence_frame = image.copy()
            sequence_frame.source = 'FILE'
            sequence_frame.reload()
            image = sequence_frame
        dir.mkdir(parents=True, exist_ok=True)
        full_path = Path(dir, tiff_name)
        srgb = bitmap_color_space_id(image) in SRGB_IDS
        if image.is_float:
            # Classic Tool accepts 8-bit TIFFs. Later kits support 16-bit sources.
            depth = 8 if utils.get_game() in CLASSIC_GAMES else 16
            write_float_image_tiff(image, full_path, depth=depth, srgb=srgb)
            return str(full_path.relative_to(data_dir))
        if bitmap_color_space_id(image) == DATA:
            write_image_tiff(image, full_path)
            return str(full_path.relative_to(data_dir))
        temp_scene = bpy.data.scenes.new("temp_tiff_export_scene")
        settings = temp_scene.render.image_settings
        settings.file_format = "TIFF"
        settings.color_mode = "RGBA" if image.alpha_mode != "NONE" else "RGB"
        settings.color_depth = "8"
        settings.tiff_codec = "NONE"
        temp_scene.view_settings.view_transform = 'Standard' if srgb else 'Raw'
        temp_scene.view_settings.look = 'None'
        image.save_render(filepath=str(full_path), scene=temp_scene)
        return str(full_path.relative_to(data_dir))
    finally:
        if temp_scene is not None:
            bpy.data.scenes.remove(temp_scene)
        if sequence_frame is not None:
            bpy.data.images.remove(sequence_frame)
