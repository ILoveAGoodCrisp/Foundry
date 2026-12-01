"""Keep H2 decorator model names and class references through Tool imports."""
import json
from pathlib import Path

from ..exceptions import ExportCancelled
from ..tags.backend import TagDocument, read_only_tags

MODEL_NAME = 'foundry_h2_decorator_model'
DEFAULT_SHADER = Path('shaders/invalid.shader')


def ensure_default_shader(tags_root):
    """Supply the normal opaque fallback without changing an existing shader."""
    path = Path(tags_root) / DEFAULT_SHADER
    if not path.is_file():
        with TagDocument(path, tags_root=tags_root, game='halo2') as tag:
            root = tag.tag.root()
            tag.set_reference(root, 'template', 'shaders/shader_templates/opaque/tex_bump.shader_template')
            tag.required_field(root, 'material name').set('default_material')
            tag.required_field(root, 'lightmap specular brightness').set(1.)
            tag.tag_has_changes = True
    return str(DEFAULT_SHADER)


def child_name(ob, used):
    ob = getattr(ob, 'ob', ob)
    name = ob.get(MODEL_NAME) or ob.name
    if name.casefold() in used and used[name.casefold()] != ob:
        base = ob.name
        name = base
        index = 1
        while name.casefold() in used:
            name = f'{base}_{index}'
            index += 1
    used[name.casefold()] = ob
    ob[MODEL_NAME] = name
    return name


def shader_path(ob):
    ob = getattr(ob, 'ob', ob)
    paths = {slot.material.nwo.shader_path.strip() for slot in ob.material_slots
             if slot.material and slot.material.nwo.shader_path.strip()}
    if len(paths) > 1:
        raise ExportCancelled(f'Halo 2 decorator model {ob.name!r} needs one shader')
    return next(iter(paths), str(DEFAULT_SHADER))


def manifest_path(asset_path, asset_name):
    return Path(asset_path, asset_name + '.decorator_models.json')


def is_quad_only(path, tags_root):
    """Recognize authored quad settings that need no model compilation."""
    path = Path(path)
    if path.suffix.lower() != '.decorator_set' or not path.is_file():
        return False
    with read_only_tags(), TagDocument(path, tags_root=tags_root, game='halo2', must_exist=True) as tag:
        root = tag.tag.root()
        if any(tag.block(root, name) for name in ('models', 'raw vertices', 'indices')):
            return False
        classes = tag.block(root, 'classes')
        shaders = tag.block(root, 'shaders')
        has_permutations = False
        for row in classes:
            if str(tag.value(row, 'type')) not in {
                    'screen facing quad', 'axis rotating quad', 'floating decal', 'projected decal'}:
                return False
            for permutation in tag.block(row, 'permutations'):
                shader = int(tag.value(permutation, 'shader'))
                if not 0 <= shader < len(shaders) or tag.reference(shaders[shader], 'shader') is None:
                    return False
                has_permutations = True
        return has_permutations


class DecoratorUpdate:
    def __init__(self, destination, tags_root, children, manifest):
        self.destination, self.tags_root = destination, tags_root
        self.children = {name.casefold() for name in children}
        self.old_names = []
        if Path(destination).is_file():
            with TagDocument(destination, tags_root=tags_root, game='halo2', must_exist=True) as tag:
                self.old_names = [str(tag.value(row, 'model name'))
                                  for row in tag.block(tag.tag.root(), 'models')]
        self.shaders = {}
        if Path(manifest).is_file():
            try:
                data = json.loads(Path(manifest).read_text(encoding='utf-8'))
                if data['version'] != 1 or not isinstance(data['shaders'], dict):
                    raise ValueError('invalid decorator model settings')
                self.shaders = {name.casefold(): shader for name, shader in data['shaders'].items()}
            except (ValueError, KeyError, TypeError) as error:
                raise ExportCancelled(f'Cannot read decorator model settings: {error}') from error

    def finish(self):
        with TagDocument(self.destination, tags_root=self.tags_root, game='halo2', must_exist=True) as tag:
            root = tag.tag.root()
            models = tag.block(root, 'models')
            # Tool leaves removed model names as empty rows. Compact those rows
            # and remap classes using the pre-import names, never their indices.
            for index in reversed(range(len(models))):
                if str(tag.value(models[index], 'model name')).casefold() not in self.children:
                    models.delete(index)
            indices = {str(tag.value(row, 'model name')).casefold(): i for i, row in enumerate(models)}
            classes = tag.block(root, 'classes')
            for class_row in classes:
                if str(tag.value(class_row, 'type')) != 'model':
                    continue
                permutations = tag.block(class_row, 'permutations')
                for i in reversed(range(len(permutations))):
                    row = permutations[i]
                    old_index = int(tag.value(row, 'index'))
                    if not 0 <= old_index < len(self.old_names):
                        raise ExportCancelled('Decorator permutation has an invalid source model index')
                    name = self.old_names[old_index].casefold()
                    if name not in indices:
                        permutations.delete(i)
                    else:
                        tag.required_field(row, 'index').set(indices[name])
            old_names = {name.casefold() for name in self.old_names}
            new_names = [name for name in indices if name not in old_names]
            if new_names:
                model_class = next((row for row in classes if str(tag.value(row, 'type')) == 'model'), None)
                if model_class is None:
                    model_class = classes[classes.add()]
                    tag.required_field(model_class, 'name').set('models')
                    tag.required_field(model_class, 'type').set(0)
                    tag.required_field(model_class, 'scale').set(1.)
                permutations = tag.block(model_class, 'permutations')
                shaders = tag.block(root, 'shaders')
                shader_indices = {}
                for i, row in enumerate(shaders):
                    reference = tag.reference(row, 'shader')
                    if reference:
                        shader_indices[reference.RelativePathWithExtension.casefold()] = i
                for name in new_names:
                    # Older source manifests recorded no shader for meshes
                    # without a material. Tags Only must accept those too.
                    shader = self.shaders.get(name) or str(DEFAULT_SHADER)
                    if Path(shader) == DEFAULT_SHADER:
                        shader = ensure_default_shader(self.tags_root)
                    if not (Path(self.tags_root) / shader).is_file():
                        raise ExportCancelled(f'Assign an existing shader to new decorator model {name!r} and export its sources')
                    key = shader.replace('/', '\\').casefold()
                    if key not in shader_indices:
                        shader_indices[key] = shaders.add()
                        tag.set_reference(shaders[shader_indices[key]], 'shader', shader)
                    row = permutations[permutations.add()]
                    tag.required_field(row, 'name').set(str(tag.value(models[indices[name]], 'model name')))
                    tag.required_field(row, 'index').set(indices[name])
                    tag.required_field(row, 'shader').set(shader_indices[key])
                    tag.required_field(row, 'distribution weight').set(1)
                    tag.required_field(row, 'scale').set(tag.api.RealBounds(1., 1.))
                    for field in ('tint 1', 'tint 2'):
                        tag.required_field(row, field).set(tag.api.RgbColor(0xFFFFFFFF))
            tag.tag_has_changes = True
