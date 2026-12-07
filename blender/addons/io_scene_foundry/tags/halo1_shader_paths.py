"""Preserve selected H1 shader paths across Tool's basename-only lookup."""
from contextlib import contextmanager
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory

from blam_tags import Point2d, RealRgbColor

from .backend import TagDocument


LEGACY_INVALID_SHADER_PATH = Path('shaders/invalid_foundry.shader_transparent_generic')
# Tool matches by basename. Keep the previous tag available for compiled assets.
INVALID_SHADER_PATH = Path('shaders/invalid_foundry_env.shader_environment')
INVALID_BITMAP_PATH = INVALID_SHADER_PATH.with_suffix('.bitmap')


def ensure_invalid_shader(tags_root):
    """Provide one opaque 50% grey environment shader for BSPs and models."""
    if not (Path(tags_root) / INVALID_BITMAP_PATH).is_file():
        _create_invalid_bitmap(tags_root)
    path = Path(tags_root) / INVALID_SHADER_PATH
    if not path.is_file():
        with TagDocument(INVALID_SHADER_PATH, tags_root=tags_root, game='halo1') as shader:
            if shader.tag_is_new:
                root = shader.tag.root()
                diffuse = shader.required_field(root, 'diffuse').as_struct()
                radiosity = shader.required_field(root, 'radiosity').as_struct()
                white = RealRgbColor(1.0, 1.0, 1.0)
                shader.set_reference(diffuse, 'base map', INVALID_BITMAP_PATH)
                shader.required_field(diffuse, 'material color').set(white)
                shader.required_field(radiosity, 'tint color').set(white)
    return path


def _create_invalid_bitmap(tags_root):
    with TagDocument(INVALID_BITMAP_PATH, tags_root=tags_root, game='halo1') as bitmap:
        if not bitmap.tag_is_new:
            return
        root = bitmap.tag.root()
        bitmap.required_field(root, 'encoding format').set('32-bit')
        bitmap.required_field(root, 'usage').set('default')
        # Packed BGRA pixels for the 4x4 base image and its 2x2 and 1x1 mipmaps.
        bitmap.required_field(root, 'processed pixel data').set(bytes((128, 128, 128, 255)) * 21)
        sequences = bitmap.block(root, 'sequences')
        bitmap.required_field(sequences[sequences.add()], 'bitmap count').set(1)
        images = bitmap.block(root, 'bitmaps')
        image = images[images.add()]
        bitmap.required_field(image, 'signature').set(bitmap.api.parse_group_tag('bitm'))
        bitmap.required_field(image, 'width').set(4)
        bitmap.required_field(image, 'height').set(4)
        bitmap.required_field(image, 'depth').set(1)
        bitmap.required_field(image, 'format').set('X8R8G8B8')
        bitmap.required_field(image, 'flags').set_flag('power of two dimensions', True)
        bitmap.required_field(image, 'registration point').set(Point2d(2, 2))
        bitmap.required_field(image, 'mipmap count').set(2)


@contextmanager
def shader_import_paths(tags_root, expected):
    """Provide aliases only for names that cannot select an original tag.

    Distinct JMS names prevent Tool from merging different shaders sharing a
    basename. Aliases live until their compiled references have been repaired.
    """
    tags_root = Path(tags_root).resolve()
    aliases = [(name, tags_root / path) for name, path in expected.items()
               if name.casefold() != Path(path).stem.casefold()]
    if not aliases:
        yield expected
        return
    folder = tags_root / 'shaders'
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='foundry_import_', dir=folder) as temporary:
        for name, source in aliases:
            copy2(source, Path(temporary) / (name + source.suffix))
        yield expected


def repair_shader_references(path, tags_root, expected):
    """Check native BSP/model shader references and save only mismatches."""
    changed = 0
    with TagDocument(path, tags_root=tags_root, game='halo1', must_exist=True) as tag:
        root = tag.tag.root()
        if tag.system_path.suffix == '.scenario_structure_bsp':
            records = list(tag.block(root, 'collision materials'))
            for lightmap in tag.block(root, 'lightmaps'):
                records.extend(tag.block(lightmap, 'materials'))
        elif tag.system_path.suffix in {'.model', '.gbxmodel'}:
            records = list(tag.block(root, 'shaders'))
        else:
            raise ValueError(f'Unsupported H1 geometry tag: {path}')
        for record in records:
            reference = tag.reference(record, 'shader')
            # Special BSP materials such as +sky have no shader reference.
            if reference is None:
                continue
            name = reference.ShortName.casefold()
            if name not in expected:
                raise ValueError(f'{path}: cannot identify compiled shader {reference.RelativePathWithExtension}')
            wanted = expected[name]
            current = reference.RelativePathWithExtension.replace('/', '\\').casefold()
            if current != str(wanted).replace('/', '\\').casefold():
                tag.set_reference(record, 'shader', wanted)
                changed += 1
    return changed
