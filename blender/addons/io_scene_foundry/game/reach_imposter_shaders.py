"""Rebuild Reach's object-capture shader permutations in a private tag tree."""
from pathlib import Path
import re
from stat import S_IREAD, S_IWRITE

from ..tags.backend import TagDocument, read_only_tags


ENTRY_POINTS = Path('shaders/templated/entry_points.hlsl_include')
CAPTURE_ENTRIES = {'imposter_static_lighting_sh', 'imposter_static_lighting_prt_ambient'}
# These Reach shader sources include the shared entry points. Foliage, glass,
# fur and terrain have their own lighting implementations.
SHARED_LIGHTING = {'templated/custom', 'templated/halogram', 'templated/mux', 'templated/shader'}
SOURCE_EDITS = (
    (b'#if defined(PIXEL_SHADER) && defined(xenon)',
     b'#if defined(PIXEL_SHADER) && (defined(xenon) || (DX_VERSION == 11))'),
    (b'get_shadow_mask(shadow_mask, fragment_position);',
     b'if (k_boolean_enable_imposter_capture_place_holder) shadow_mask= 1; '
     b'else get_shadow_mask(shadow_mask, fragment_position);'),
    (b'analytical_mask= get_analytical_mask(Camera_Position_PS - fragment_to_camera_world,vmf_lighting_coefficients);',
     b'analytical_mask= k_boolean_enable_imposter_capture_place_holder ? float3(1,1,1) : '
     b'get_analytical_mask(Camera_Position_PS - fragment_to_camera_world,vmf_lighting_coefficients);'),
)


def capture_templates(source):
    """Find the compiler-managed templates used by the selected render model."""
    kwargs = dict(tags_root=source.tags, game='reach', must_exist=True, allow_linked_read=True)
    with read_only_tags(), TagDocument(source.model_tag, **kwargs) as model:
        render_ref = model.reference(model.tag.root(), 'render model')
        with TagDocument(render_ref, **kwargs) as render:
            materials = render.block(render.tag.root(), 'materials')
            shaders = {render.reference(row, 'render method', skip_unsupported=True) for row in materials}

        definitions = {}
        templates = set()
        for shader in sorted(filter(None, shaders), key=lambda ref: ref.RelativePathWithExtension.casefold()):
            if not Path(shader.Filename).is_file():
                continue  # Keep the renderer's fallback for missing material tags.
            with TagDocument(shader, **kwargs) as document:
                method = document.tag.root().field('render_method')
                method = method.as_struct() if method is not None else None
                if method is None:
                    continue
                definition = document.reference(method, 'definition')
                if definition is None or not Path(definition.Filename).is_file():
                    continue
                relative = Path(definition.RelativePathWithExtension)
                # Tool writes beside the definition. That subtree is private in the capture kit.
                if relative.is_absolute() or relative.parts[0].casefold() != 'shaders' or '..' in relative.parts:
                    continue
                if relative not in definitions:
                    with TagDocument(definition, **kwargs) as tag:
                        root = tag.tag.root()
                        location = (tag.value(root, 'location') or '').replace('\\', '/').casefold()
                        has_capture = location in SHARED_LIGHTING and any(
                            row.field('entry point').value in CAPTURE_ENTRIES
                            for row in tag.block(root, 'entry_points'))
                        definitions[relative] = len(tag.block(root, 'categories')) if has_capture else 0
                count = definitions[relative]
                if not count:
                    continue
                folder = relative.parent / (relative.stem + '_templates')
                postprocess = document.block(method, 'postprocess')
                template = document.reference(postprocess[0], 'shader template') if len(postprocess) else None
                if template is not None:
                    actual = Path(template.RelativePathWithExtension)
                    if actual.parent != folder or not re.fullmatch(r'(?:_-?\d+)+', actual.stem):
                        continue  # An explicitly authored template is outside Tool's generated namespace.
                    stem = actual.stem
                else:
                    options = [max(0, row.fields()[0].value) for row in document.block(method, 'options')]
                    stem = ''.join(f'_{value}' for value in (options + [0] * count)[:count])
                templates.add((relative.with_suffix(''), folder / stem))
        return sorted(templates, key=lambda pair: pair[1])


def _patch_source(tags):
    with TagDocument(ENTRY_POINTS, tags_root=tags, game='reach', must_exist=True) as document:
        field = document.required_field(document.tag.root(), 'include file')
        original = source = field.as_data()
        for old, new in SOURCE_EDITS:
            if source.count(new) == 1:
                continue
            if source.count(old) != 1:
                raise ValueError(f'Cannot apply the Reach capture lighting fix to {ENTRY_POINTS}. '
                                 'The shader source differs from the supported version.')
            source = source.replace(old, new, 1)
        if source != original:
            # The private copy can inherit the checkout's read-only attribute.
            document.system_path.chmod(S_IREAD | S_IWRITE)
            field.set(source)
            document.tag_has_changes = True


def rebuild(working, templates, compile_template):
    tags = working / 'tags'
    _patch_source(tags)
    for definition, stem in templates:
        outputs = [stem.with_suffix(suffix) for suffix in ('.render_method_template', '.vertex_shader', '.pixel_shader')]
        for relative in outputs:
            path = tags / relative
            if path.is_file():
                path.chmod(S_IREAD | S_IWRITE)
                path.unlink()
        compile_template(definition, stem.name)
        paths = [tags / relative for relative in outputs]
        if not all(path.is_file() and path.stat().st_size for path in paths):
            raise RuntimeError(f'Tool did not rebuild the Reach shader template {stem.name}')
