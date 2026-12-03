"""In-memory Reach performance editing. Only an explicit save writes tags.

Native block snapshots preserve unnamed fields, unknown flag bits and nested
records while editing or duplicating definitions. Existing performance indices
remain stable; role reordering remaps the native role references.
"""
from hashlib import sha256
import math
from pathlib import Path, PureWindowsPath
import shutil
import uuid

from ..tags.backend import TagDocument, group_names, PROFILES
from .remote_mantini import tag_path

documents = {}


def clear():
    for doc in documents.values(): doc.close()
    documents.clear()


class Document:
    def __init__(self, project, scenario, *, tags_root=None):
        self.project = Path(project).resolve()
        self.tags = Path(tags_root).resolve() if tags_root is not None else self.project / 'tags'
        self.scenario = tag_path(self.tags, scenario, 'scenario')
        self.doc = TagDocument(self.scenario, tags_root=self.tags, game='reach', must_exist=True)
        self._bind()
        self.files = self._files()
        self.hashes = {path: sha256(path.read_bytes()).digest() for path in self.files}
        documents[self.key] = self

    @classmethod
    def from_scenario(cls, document):
        """Edit an existing transaction document without owning its lifetime."""
        model = cls.__new__(cls)
        model.doc = document
        model.tags, model.project = document.tags_root, document.tags_root.parent
        model.scenario = document.path
        model._bind(integrated=True)
        return model

    def _bind(self, *, integrated=False):
        self.integrated = integrated
        self.original_count = len(self.doc.block(self.doc.tag.root(), 'thespian'))
        self._remember_indices()
        self.dirty, self.revision = False, 0
        self.owner = uuid.uuid4().hex
        self.cast_spec = None
        self.key = uuid.uuid4().hex

    @staticmethod
    def generated(path, name):
        return (path == ['thespian'] and name == 'template index'
                or path[-1] == 'Script fragments' and name in {'script name', 'compile state'})

    def close(self):
        # Never let context-manager implicit saving commit an abandoned draft.
        self.doc.__exit__(RuntimeError, None, None)

    def _remember_indices(self):
        # Compiled scenario scripts also contain point indices. Keep existing
        # indices stable rather than only repairing the visible performance refs.
        self.original_points = {}
        scripts = self.doc.block(self.doc.tag.root(), 'scripting data')
        for script_index, row in enumerate(scripts):
            path = ['scripting data', script_index, 'point sets']
            groups = self.block(path)
            self.original_points[tuple(path)] = len(groups)
            for index, group in enumerate(groups):
                self.original_points[tuple([*path, index, 'points'])] = len(self.doc.block(group, 'points'))

    def block(self, path):
        root = self.doc.tag.root()
        for offset in range(0, len(path) - 1, 2):
            root = self.doc.block(root, path[offset])[path[offset + 1]]
        return self.doc.block(root, path[-1])

    def row(self, path, index): return self.block(path)[index]

    def changed(self):
        self.dirty = True
        self.revision += 1

    def performance_names(self):
        return tuple(str(self.doc.value(row, 'name') or '') for row in self.block(['thespian']))

    def label(self, row, index):
        for name in ('name', 'Actor name', 'animation', 'dialog', 'sync action name', 'fragment'):
            field = row.field(name)
            if field is not None and field.value:
                return f'{index}: ' + str(field.value).replace('\n', ' ')[:100]
        return str(index)

    def _walk(self, row):
        for field in row.fields():
            if field.type_name == 'block':
                for child in field.as_block(): yield from self._walk(child)
            elif field.type_name == 'struct':
                yield from self._walk(field.as_struct())
            else: yield field

    def _files(self):
        result = [self.doc.system_path]
        field = self.doc.tag.root().field('scenario resources')
        if field is not None:
            for row in field.as_block():
                for item in self._walk(row):
                    if item.type_name == 'tag reference' and item.value:
                        group, relative = item.value
                        names = group_names(str(self.doc.definitions / PROFILES['reach'] / '_meta.json'))
                        extension = names.get(self.doc.api.format_group_tag(group))
                        if extension:
                            path = (self.tags / (relative + '.' + extension)).resolve()
                            if not path.is_relative_to(self.tags.resolve()): raise ValueError('Scenario resource is outside this project')
                            if path.is_file() and path not in result: result.append(path)
        return result

    def choices(self, path, index, field):
        """Friendly enum/index choices, retaining an invalid existing value."""
        options = field.options()
        if options is not None and options.is_enum:
            result = [(name, name) for name in options.names]
            if str(field.value) not in options.names: result.append((str(field.value), f'Unknown value: {field.value}'))
            return result
        if 'block index' not in field.type_name: return []
        name = field.name.casefold()
        root, scope = self.doc.tag.root(), None
        if name in {'actor type', 'weapon type', 'vehicle type'} and 'custom' not in field.type_name:
            scope = self.doc.block(root, {'actor type': 'character palette', 'weapon type': 'weapon palette', 'vehicle type': 'vehicle palette'}[name])
        elif name == 'point set':
            data = self.doc.block(root, 'scripting data')
            if len(data): scope = self.doc.block(data[0], 'point sets')
        elif name == 'editor folder': scope = self.doc.block(root, 'editor folders')
        elif name in {'bsp index', 'structure bsp'}: scope = self.doc.block(root, 'structure bsps')
        elif name in {'manual reference frame', 'reference frame'}: scope = self.doc.block(root, 'reference frames')
        elif name == 'objective' and path[-1] == 'tasks': scope = self.doc.block(root, 'ai objectives')
        elif name == 'task' and path[-1] == 'tasks':
            objectives = self.doc.block(root, 'ai objectives')
            objective = self.doc.value(self.row(path, index), 'objective')
            if 0 <= objective < len(objectives): scope = self.doc.block(objectives[objective], 'tasks')
        elif len(path) >= 2 and path[0] == 'thespian':
            perf = self.block(['thespian'])[path[1]]
            if name in {'actor', 'actor type'} and 'custom' in field.type_name:
                scope = self.doc.block(perf, 'Actors')
            elif name in {'point', 'debug spawn point', 'attach to point'}:
                sets = self.doc.block(root, 'scripting data')
                point_set = int(self.doc.value(perf, 'Point set'))
                if len(sets):
                    groups = self.doc.block(sets[0], 'point sets')
                    if 0 <= point_set < len(groups): scope = self.doc.block(groups[point_set], 'points')
        result = [('-1', 'None')]
        if scope is not None:
            for number, row in enumerate(scope):
                label = self.label(row, number)
                for item in row.fields():
                    if item.type_name == 'tag reference' and item.value:
                        label = f'{number}: {item.value[1]}'
                        break
                result.append((str(number), label))
        if scope is None: return []
        current = str(field.value)
        if current not in {key for key, _ in result}: result.append((current, f'{current}: Unresolved reference'))
        return result

    def fields(self, path, index):
        rows, blocks = [], []
        for field in self.row(path, index).fields():
            name, kind, value = field.name, field.type_name, field.value
            if not name: continue
            if self.integrated and self.generated(path, name): continue
            if path[-1] == 'points' and name in {'name_id', 'sector index'}: continue
            if kind == 'block':
                blocks.append((name, len(field.as_block())))
                continue
            options = field.options()
            if options is not None and options.is_flags:
                for bit, label, enabled in options.flags:
                    rows.append(dict(name=name, label=label, kind='FLAG', value=enabled, bit=bit))
                continue
            choices = self.choices(path, index, field)
            if choices:
                rows.append(dict(name=name, label=name, kind='CHOICE', value=str(value), choices=choices))
            elif kind == 'tag reference':
                reference = self.doc.reference(self.row(path, index), name)
                rows.append(dict(name=name, label=name, kind='REFERENCE', value=reference.RelativePathWithExtension if reference else ''))
            elif hasattr(value, 'lower') and hasattr(value, 'upper') and not isinstance(value, str):
                rows.append(dict(name=name, label=name, kind='VECTOR', value=[value.lower, value.upper]))
            elif hasattr(value, 'to_array'):
                rows.append(dict(name=name, label=name, kind='VECTOR', value=list(value.to_array())))
            elif hasattr(value, 'yaw'):
                rows.append(dict(name=name, label=name, kind='VECTOR', value=[getattr(value, key) for key in ('yaw', 'pitch', 'roll') if hasattr(value, key)]))
            elif isinstance(value, str): rows.append(dict(name=name, label=name, kind='TEXT', value=value))
            elif type(value) is int: rows.append(dict(name=name, label=name, kind='INT', value=value))
            elif type(value) is float: rows.append(dict(name=name, label=name, kind='FLOAT', value=value))
        return rows, blocks

    def set(self, path, index, name, kind, value, bit=-1):
        if self.integrated and self.generated(path, name):
            raise ValueError('This field is generated by the Sapien compiler.')
        field = self.doc.required_field(self.row(path, index), name)
        old = field.value
        if kind == 'FLAG':
            options = field.options()
            label = next((label for index, label, _ in options.flags if index == bit), None) if options else None
            if label is None:
                raise ValueError('Select an available flag.')
            field.set_flag(label, bool(value))
        elif kind == 'REFERENCE':
            if value and name == 'sound effect':
                candidate = Path(value)
                if candidate.is_absolute():
                    try:
                        value = str(candidate.relative_to(self.tags))
                    except ValueError as exc:
                        raise ValueError('Choose a sound tag inside this project.') from exc
                relative = PureWindowsPath(value)
                if relative.anchor or '..' in relative.parts or any(c in value for c in '\0\r\n<>:"|?*'):
                    raise ValueError('Choose a sound tag inside this project.')
                if relative.suffix.lower() != '.sound':
                    raise ValueError('Choose a .sound tag')
                if not self.tags.joinpath(*relative.parts).is_file():
                    raise ValueError('Choose an existing sound tag inside this project.')
                # Keep the project-relative bank name even when sound assets
                # are reachable through a shared directory junction.
                reference = self.doc.api.parse_group_tag('snd!'), str(relative.with_suffix(''))
                if field.value != reference:
                    field.set(reference)
                    self.doc.tag_has_changes = True
            else:
                if value:
                    path_value = (self.tags / value).resolve()
                    if not path_value.is_relative_to(self.tags.resolve()) or not path_value.is_file():
                        raise ValueError('Choose a tag inside this project')
                self.doc.set_reference(self.row(path, index), name, value or None)
        elif kind == 'VECTOR':
            if not all(math.isfinite(component) for component in value): raise ValueError('Coordinates and angles must be finite')
            field.set(type(old)(*value))
        elif kind == 'FLOAT':
            if not math.isfinite(value): raise ValueError('Enter a finite value')
            if 'probability' in name and not 0 <= value <= 1: raise ValueError('Probability must be between 0 and 1')
            field.set(value)
        elif kind == 'CHOICE':
            options = field.options()
            field.set(int(value) if 'block index' in field.type_name or options is not None and value not in options.names else value)
        else: field.set(value)
        if not self.integrated and name == 'name' and path[-1] == 'Lines' and old != value:
            for item in self._walk(self.block(['thespian'])[path[1]]):
                if item.name == 'branch target' and item.value == old: item.set(value)
        if path[-1] == 'points':
            if name == 'name' and self.row(path, index).field('name_id') is not None:
                self.row(path, index).field('name_id').set(value)
            if name == 'position' and self.row(path, index).field('sector index') is not None:
                self.row(path, index).field('sector index').set(-1)
        self.changed()

    def palette_tag(self, path, index, name, value):
        palettes = {'Actor type': 'character palette', 'Weapon type': 'weapon palette', 'Vehicle type': 'vehicle palette'}
        if len(path) != 3 or path[-1] != 'Actors' or name not in palettes: raise ValueError('Select a role palette field')
        value = tag_path(self.tags, value, {'Actor type': 'character', 'Weapon type': 'weapon', 'Vehicle type': 'vehicle'}[name])
        palette = self.doc.block(self.doc.tag.root(), palettes[name])
        selected = None
        for number, row in enumerate(palette):
            for field in row.fields():
                if field.type_name == 'tag reference':
                    reference = self.doc.reference(row, field.name)
                    if reference and reference.RelativePathWithExtension.replace('\\', '/').casefold() == value.replace('\\', '/').casefold(): selected = number
                    break
        if selected is None:
            selected = palette.add()
            row = palette[selected]
            reference = next(field.name for field in row.fields() if field.type_name == 'tag reference')
            self.doc.set_reference(row, reference, value)
        self.doc.required_field(self.row(path, index), name).set(selected)
        self.changed()

    def role_references(self, perf_index):
        """Yield each authored role selector and the row path used by the inspector."""
        def walk(row, path):
            for field in row.fields():
                kind = field.type_name
                if kind == 'block':
                    for i, child in enumerate(field.as_block()):
                        yield from walk(child, (*path, field.name, i))
                elif kind == 'struct':
                    yield from walk(field.as_struct(), path)
                elif 'custom' in kind and 'block index' in kind and field.name.casefold() in {'actor', 'actor type'}:
                    yield path, field

        yield from walk(self.row(['thespian'], perf_index), ('thespian', perf_index))

    def _index_references(self, path):
        if len(path) == 3 and path[0] == 'thespian' and path[-1] == 'Actors':
            return [field for _, field in self.role_references(path[1])]
        if path[0] == 'scripting data' and path[-1] == 'point sets':
            return [self.doc.required_field(row, 'Point set') for row in self.block(['thespian'])]
        if path[0] == 'scripting data' and path[-1] == 'points':
            result = []
            for perf in self.block(['thespian']):
                if self.doc.value(perf, 'Point set') != path[-2]: continue
                result.extend(field for field in self._walk(perf) if 'block index' in field.type_name and
                              field.name.casefold() in {'point', 'attach to point', 'debug spawn point'})
            return result
        return []

    def edit(self, path, index, action):
        block = self.block(path)
        root = path == ['thespian']
        map_points = path[0] == 'scripting data'
        original_count = self.original_points.get(tuple(path), 0)
        if action == 'ADD':
            if len(block) >= 512: raise ValueError('This list is full')
            index = block.add()
            row = block[index]
            for field in row.fields():
                if 'block index' in field.type_name: field.set(-1)
            if map_points:
                for field in row.fields():
                    if 'block index' in field.type_name or field.name in {'bsp index', 'sector index'}: field.set(-1)
            if root:
                row.field('Point set').set(-1)
                row.field('flags').set_flag('not initially placed', True)
        elif action == 'DUPLICATE':
            if not 0 <= index < len(block): raise ValueError('Select an item')
            if len(block) >= 512: raise ValueError('This list is full')
            index = block.paste(len(block), block.snapshot(index)) if root or map_points else block.duplicate(index)
            if not root and not map_points:
                for field in self._index_references(path):
                    if field.value >= index: field.set(field.value + 1)
        elif action == 'DELETE':
            if not 0 <= index < len(block): raise ValueError('Select an item')
            if root and index < self.original_count and not self.integrated:
                raise ValueError('Existing performance indices are retained. Disable its placement flag or clear its lines instead.')
            if map_points and index < original_count:
                raise ValueError('Existing map point indices are retained for compiled scenario scripts; edit the point in place instead')
            refs = self._index_references(path)
            if any(field.value == index for field in refs): raise ValueError('This item is referenced by a performance; clear those bindings first')
            for field in refs:
                if field.value > index: field.set(field.value - 1)
            block.delete(index)
            index = max(0, min(index, len(block) - 1))
        else:
            if root and not self.integrated: raise ValueError('Existing performance indices stay fixed')
            target = index + (-1 if action == 'UP' else 1)
            if not 0 <= target < len(block): return index
            if map_points and min(index, target) < original_count:
                raise ValueError('Existing map point indices are retained for compiled scenario scripts')
            block.move_element(index, target)
            for field in self._index_references(path):
                if field.value == index: field.set(target)
                elif field.value == target: field.set(index)
            index = target
        if action in {'ADD', 'DUPLICATE'}:
            row = block[index]
            if self.integrated and root:
                # The new definition needs its own script and global binding.
                for name, value in (('script name', ''), ('global name', ''), ('template index', -1)):
                    row.field(name).set(value)
                if action == 'DUPLICATE':
                    for line in self.doc.block(row, 'Lines'):
                        for fragment in self.doc.block(line, 'Script fragments'):
                            for name, value in (('script name', ''), ('compile state', 0)):
                                if (field := fragment.field(name)) is not None:
                                    field.set(value)
            if action == 'ADD' and row.field('probability') is not None: row.field('probability').set(1.0)
            for name in ('name', 'Actor name'):
                field = row.field(name)
                if field is None: continue
                names = {str(other.field(name).value) for number, other in enumerate(block) if number != index}
                base = str(field.value or path[-1].replace(' ', '_').lower())
                candidate, suffix = base, 1
                while candidate in names:
                    candidate = f'{base}_{suffix}'
                    suffix += 1
                field.set(candidate)
                if row.field('name_id') is not None: row.field('name_id').set(candidate)
        self.changed()
        return index

    def validate(self):
        names = self.performance_names()
        if any(not name for name in names) or len(set(names)) != len(names): raise ValueError('Performance names must be nonempty and unique')
        for perf in self.block(['thespian']):
            roles = self.doc.block(perf, 'Actors')
            names = [str(self.doc.value(role, 'Actor name')) for role in roles]
            if any(not name for name in names) or len(set(names)) != len(names): raise ValueError('Role names must be nonempty and unique')
            for line in self.doc.block(perf, 'Lines'):
                if not -1 <= self.doc.value(line, 'Actor') < len(roles): raise ValueError('A line refers to a missing role')
                low, high = self.doc.value(line, 'sleep minimum'), self.doc.value(line, 'sleep maximum')
                if not 0 <= low <= high: raise ValueError('Line sleep range must be nonnegative, with minimum no greater than maximum')

    def save(self, copy_path=''):
        self.validate()
        for path, digest in self.hashes.items():
            if not path.is_file() or sha256(path.read_bytes()).digest() != digest:
                raise ValueError('Scenario or resource changed on disk; reload it before saving')
        if copy_path:
            target = (self.tags / copy_path).resolve()
            if not target.is_relative_to(self.tags.resolve()) or target.suffix.lower() != '.scenario': raise ValueError('Save the copy as a scenario inside this project tags folder')
            if target == self.doc.system_path: return self.save()
            if target.exists(): raise ValueError('The copy already exists; choose a new filename')
            if len(self.files) > 1: raise ValueError('Save As is available for embedded scenarios. Split scenarios must be saved with their resources.')
            target.parent.mkdir(parents=True, exist_ok=True)
            self.doc.tag.write_atomic(target)
            return str(target)
        backup = self.project / 'user/all/mantini/backups' / uuid.uuid4().hex
        for path in self.files:
            destination = backup / path.relative_to(self.tags.resolve())
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        self.doc.tag_has_changes = True
        self.doc.save()
        self.hashes = {path: sha256(path.read_bytes()).digest() for path in self.files}
        self.original_count = len(self.block(['thespian']))
        self._remember_indices()
        self.dirty = False
        return str(backup)

    def roles(self, index):
        result = []
        root = self.doc.tag.root()
        perf = self.block(['thespian'])[index]
        scripts = self.doc.block(root, 'scripting data')
        groups = self.doc.block(scripts[0], 'point sets') if len(scripts) else ()
        set_index = self.doc.value(perf, 'Point set')
        group = groups[set_index] if 0 <= set_index < len(groups) else None
        points = self.doc.block(group, 'points') if group is not None else ()
        for role in self.doc.block(perf, 'Actors'):
            item = dict(name=str(self.doc.value(role, 'Actor name')), character='', weapon='', vehicle='', spawn_point='')
            point_index = self.doc.value(role, 'debug spawn point')
            if 0 <= point_index < len(points):
                item['spawn_point'] = str(self.doc.value(group, 'name')) + '/' + str(self.doc.value(points[point_index], 'name'))
            for field, palette, key in (('Actor type', 'character palette', 'character'), ('Weapon type', 'weapon palette', 'weapon'), ('Vehicle type', 'vehicle palette', 'vehicle')):
                number = self.doc.value(role, field)
                rows = self.doc.block(root, palette)
                if 0 <= number < len(rows):
                    for value in rows[number].fields():
                        if value.type_name == 'tag reference':
                            reference = self.doc.reference(rows[number], value.name)
                            if reference: item[key] = reference.RelativePathWithExtension
                            break
            result.append(item)
        return result
