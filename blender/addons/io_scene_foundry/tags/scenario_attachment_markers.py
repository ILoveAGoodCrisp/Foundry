"""Small, cached marker/node metadata; never imports render geometry."""
from pathlib import Path


def field(row, name):
    result = row.field(name)
    if result is not None: return result
    for child in row.fields_all():
        if child.type_name == 'struct':
            result = field(child.as_struct(), name)
            if result is not None: return result
    return None


class Catalog:
    def __init__(self, document):
        self.api, self.root = document.api, Path(document.tags_root)
        self.cache = {}

    def get(self, definition):
        key = definition.replace('\\', '/').casefold()
        old = self.cache.get(key)
        def stamp(path):
            s = path.stat()
            return s.st_mtime_ns, s.st_size
        if old and all(stamp(p) == s for p, s in old[0]): return old[1]
        paths = []
        def read(path):
            p = self.root / path
            paths.append((p, stamp(p)))
            try:
                return self.api.TagFile.read(p)
            except self.api.BlamTagsError as exc:
                raise ValueError(f'Could not read model markers from {path}: {exc}') from exc
        def reference(row, name, extension):
            f = field(row, name)
            return f.value[1] + '.' + extension if f is not None and f.value and f.value[1] else ''
        tag = read(definition)
        model_path = reference(tag.root(), 'model', 'model')
        result = dict(nodes=[], node_names=[], markers={}, model=model_path)
        if model_path:
            model = read(model_path)
            render_path = reference(model.root(), 'render model', 'render_model')
            if render_path:
                render = read(render_path)
                def vector(row, name): return tuple(row.field(name).value.to_array())
                for row in render.root().field('nodes').as_block():
                    result['node_names'].append(row.field('name').value)
                    result['nodes'].append((row.field('parent node').value, vector(row, 'default translation'), vector(row, 'default rotation')))
                for group in render.root().field('marker groups').as_block():
                    result['markers'][group.field('name').value] = tuple(
                        (row.field('node index').value, vector(row, 'translation'), vector(row, 'rotation'),
                         row.field('scale').value, row.field('region index').value, row.field('permutation index').value)
                        for row in group.field('markers').as_block())
        self.cache[key] = paths, result
        return result

    def validate(self, point, parent):
        from .scenario_attachments import PARENT
        for label, target in (('parent marker', parent), ('connection marker', point)):
            name = point.options.get((*PARENT, label), '')
            if not name: continue
            if target is None or not point.parent_name:
                raise ValueError(f'{point.name}: choose a scenario parent before setting attachment markers')
            if not name.isascii() or len(name) > 127:
                raise ValueError('Attachment markers require at most 127 ASCII characters')
            if not self.get(target.definition)['markers'].get(name):
                raise ValueError(f'{point.name}: {label} {name!r} is absent from {target.definition}')
