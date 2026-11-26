"""Validate/load dependencies before publishing any placement replacement.

Successfully loaded tags remain cached through undo. Full flock palettes can
reuse unreferenced slots. Authored references decide what is used on disk.
"""
from collections import Counter
from pathlib import Path, PureWindowsPath
import struct
import time

from .sapien_objective_tree import PendingEdit
from .sapien_staging import Arena
from . import sapien_sync_native as native
from .object_transform import key
from ..tags.backend import group_names, PROFILES
from ..tags.scenario_objects import object_types
from ..tags.scenario_ai import block
from ..tags.scenario_markers import block_definition


SPECS = {name: (palette, 'name', extension) for name, palette, extension, *_ in object_types('reach')}
SPECS['characters'] = ('character palette', 'reference', 'character')
FLOCK_CATEGORIES = ('flock_definitions', 'creatures', 'big_battle_creatures')
SPECS['flock_definitions'] = ('flock palette', 'reference', 'flock')
SPECS['big_battle_creatures'] = ('big battle creature palette', 'reference', 'big_battle_creature')
AI_CATEGORIES = {kind: next(name for name, (palette, _, _) in SPECS.items() if palette == kind+' palette')
                 for kind in ('character', 'weapon', 'vehicle', 'equipment')}


def shared(owner):
    """One set of native palette slots for every writer in this session."""
    if not hasattr(owner.objectives, 'palettes'):
        owner.objectives.palettes = Palettes(owner)
    return owner.objectives.palettes


def tag_path(value):
    """An engine tag name, never an absolute path or a traversal."""
    p = PureWindowsPath(value)
    if p.drive or p.root or '..' in p.parts or not p.suffix or any(c in value for c in '\0\r\n<>:"|?*'):
        raise PendingEdit('Choose a tag inside the project tags folder')
    path = str(p).lower()
    stem = str(p.with_suffix(''))
    if not stem.isascii() or len(stem.encode('ascii')) >= 256:
        raise PendingEdit('Sapien tag names must be ASCII and shorter than 256 bytes')
    return path


def references(row):
    for field in row.fields_all():
        if field.type_name == 'tag reference':
            value = field.value
            if value and value[1]: yield value
        elif field.type_name == 'struct': yield from references(field.as_struct())
        elif field.type_name in {'block', 'array'}:
            for child in field.as_block() if field.type_name == 'block' else field.as_array():
                yield from references(child)


class Dependencies:
    def __init__(self, document):
        self.root, self.api = document.tags_root, document.api
        self.groups = group_names(str(document.definitions/PROFILES['reach']/'_meta.json'))
        self.cache = {}

    def validate(self, requested, deadline, resident=None):
        visited = set(); pending = [(tag_path(p), '') for p in requested]
        while pending:
            path, parent = pending.pop()
            if path in visited: continue
            if len(visited) >= 16384: raise PendingEdit('Too many tag dependencies; inspect this tag before loading it')
            if time.monotonic() >= deadline: raise PendingEdit('Dependency validation timed out; retry the pending changes')
            visited.add(path)
            # Project-relative references can legitimately pass through a
            # project junction. Only names, never resolved absolute paths,
            # are submitted to Sapien. These reads never save a dependency.
            file = self.root/Path(path)
            try: stat = file.stat()
            except OSError as exc:
                detail = f' (referenced by {parent})' if parent else ''
                raise PendingEdit(f'Missing or unreadable tag: {path}{detail}') from exc
            # Sapien reuses resident dependencies rather than reloading them.
            # Their optional/editor references may intentionally be absent in
            # shipped kits. Validate newly loaded trees, not unrelated shader
            # authoring defaults behind an already resolved engine resource.
            if resident is not None and resident(path): continue
            signature = stat.st_size, stat.st_mtime_ns
            cached = self.cache.get(path)
            if cached is None or cached[0] != signature:
                try:
                    tag = self.api.TagFile.read(file)
                    expected = next((g for g, ext in self.groups.items() if ext == file.suffix[1:]), None)
                    group_tag = tag.group_tag if isinstance(tag.group_tag, str) else self.api.format_group_tag(tag.group_tag)
                    if expected is None or group_tag.rstrip() != expected:
                        raise ValueError('The file has the wrong tag group')
                    # Dependency-list streams can be stale after tag edits;
                    # inspect the actual authored references, including arrays.
                    deps = []
                    for group, name in references(tag.root()):
                        extension = self.groups.get(self.api.format_group_tag(group).rstrip())
                        if extension is None: raise ValueError(f'Unknown dependency group: {group}')
                        deps.append(tag_path(f'{name}.{extension}'))
                    del tag
                except (OSError, RuntimeError, ValueError, TypeError,
                        getattr(self.api, 'BlamTagsError', RuntimeError)) as exc:
                    raise PendingEdit(f'Cannot read {path}: {exc}') from exc
                cached = signature, tuple(dict.fromkeys(deps))
                self.cache[path] = cached
            pending.extend((dep, path) for dep in cached[1])
        return visited


def load_tags(owner, dependencies, paths, deadline, loaded, resident_paths):
    """Validate new dependency trees before loading the requested tag datums."""
    missing = tuple(dict.fromkeys(path for path in paths if path not in loaded))
    if not missing:
        return
    pointer = owner.process.sapien_sync_callback+native.SCRATCH+0x800
    groups = {extension: group for group, extension in dependencies.groups.items()}

    def resolve(path, opcode):
        group = owner.document.api.parse_group_tag(groups[PureWindowsPath(path).suffix[1:]])
        owner.process.write(pointer, str(PureWindowsPath(path).with_suffix('')).encode('ascii')+b'\0')
        return owner.staging.operations([(opcode, group, pointer, 0, 0)], deadline)[0]

    def resident(path):
        if path not in resident_paths and resolve(path, 10) != 0xffffffff:
            resident_paths.add(path)
        return path in resident_paths

    dependencies.validate(missing, deadline, resident)
    for path in missing:
        datum = resolve(path, 8)
        owner.check()
        if datum == 0xffffffff:
            raise PendingEdit(f'Sapien could not load {path}; the current placement is unchanged. Check the game log, then retry')
        loaded[path] = datum


class Palettes:
    def __init__(self, owner):
        self.owner = owner
        from .sapien_authoring import root_layout
        self.offsets = root_layout()
        self.dependencies = Dependencies(owner.document)
        self.paths, self.loaded = {}, {}
        self.available = {}; self.headers = {}; self.listeners = []
        self.resident = set()
        self.saved_linked = {}
        linked = getattr(getattr(owner, 'poses', None), 'linked_palettes', {})
        for name, (palette, field, _) in SPECS.items():
            self.paths[name] = [key(ref.RelativePathWithExtension) if (ref := owner.document.reference(row, field)) else ''
                                for row in block(owner.document.tag.root(), palette)]
            if name in linked:
                self.saved_linked[name] = tuple(self.paths[name])
                self.paths[name] = list(linked[name])
        self.refresh()
        self.loaded.update((path, data[1]) for _, entries in self.available.values() for path, data in entries.items())

    def ai_paths(self, paths=None):
        paths = self.paths if paths is None else paths
        return {kind: paths[name][:] for kind, name in AI_CATEGORIES.items()}

    def guards(self, categories):
        result = []
        for category in categories: result.extend(self.headers[category])
        return list(dict(result).items())

    def validate_ai_save(self, palettes):
        for kind, paths in palettes.items():
            for path in paths:
                if path and key(tag_path(path)) not in self.loaded and key(path) not in self.paths[AI_CATEGORIES[kind]]:
                    raise PendingEdit(f'Cannot save the new AI tag until Sapien has loaded it: {path}. '
                                      'Repair its dependencies and use Retry AI Changes')

    def validate_save(self, edit):
        # Do not persist a new reference while its dependency check is pending
        # or has failed. Existing stock references are preserved. No engine
        # calls or dependency traversal run on Blender's save/UI thread.
        for point in edit.placements:
            path = key(tag_path(point.definition))
            if path in self.saved_linked.get(point.block, ()):
                continue
            if path not in self.loaded and path not in self.paths[point.block]:
                raise PendingEdit(f'Cannot save the new object tag until Sapien has loaded it: {path}. '
                                  'If loading failed, repair its dependencies and use Retry Pending Changes')

    def pending(self, requests):
        requests = tuple(dict.fromkeys((name, key(tag_path(path))) for name, path in requests))
        for name, path in requests:
            extension = SPECS[name][2]
            if Path(path).suffix != '.'+extension:
                raise PendingEdit(f'This palette requires a .{extension} tag')
        return [(name, path) for name, path in requests if path not in self.available[name][1]]

    def prepare(self, requests, deadline, *, reuse=None):
        o = self.owner
        pending = self.pending(requests)
        reused = reuse if reuse is not None else {}
        additions = Counter(name for name, path in pending
                            if path not in self.paths[name] and (name, path) not in reused)
        for name, count in additions.items():
            palette = SPECS[name][0]
            if len(self.paths[name]) + count > block_definition('reach', palette)['max_count']:
                raise PendingEdit(f'The {name} palette is full')
        # Validate the complete batch before loading or replacing anything.
        load_tags(o, self.dependencies, (path for _, path in pending), deadline, self.loaded, self.resident)
        return pending

    def stage(self, pending, deadline, *, reuse=None):
        return Staged(self, pending, deadline, reuse=reuse)

    def projected(self, pending, *, reuse=None):
        paths = {name: values[:] for name, values in self.paths.items()}
        for name, path in pending:
            slot = reuse.get((name, path)) if reuse else None
            if slot is not None:
                paths[name][slot] = path
            elif path not in paths[name]:
                paths[name].append(path)
        return paths

    def flock_reuse(self, requests, authored_palettes):
        """Make room for authored additions without displacing other live users."""
        pending = self.pending(requests)
        reuse, guards = {}, []
        for name, authored in zip(FLOCK_CATEGORIES, authored_palettes):
            current = self.paths[name]
            palette = SPECS[name][0]
            additions = [path for family, path in pending if family == name and path not in current]
            excess = len(current) + len(additions) - block_definition('reach', palette)['max_count']
            if excess <= 0:
                continue
            protected = set()
            if name == 'creatures':
                protected, bound_guards = self.shared_creature_slots()
                guards.extend(bound_guards)
            wanted = {key(path) for path in authored if path}
            # Empty slots first, then retired paths. Never displace a tag the
            # same request must reload into its existing slot.
            slots = sorted((i for i, path in enumerate(current) if i not in protected and path not in wanted),
                           key=lambda i: bool(current[i]))
            if len(slots) < excess:
                raise PendingEdit(f'The live {palette} is full and its remaining slots are in use.')
            reuse.update(((name, path), i) for path, i in zip(additions[:excess], slots))
        return reuse, guards

    def shared_creature_slots(self):
        """Capture the exact native selectors outside the guarded flock block."""
        owner = self.owner
        layout = owner.layout
        used, guards = set(), []

        def rows(header, definition, limit):
            stride = layout.schema['structs'][definition]['size']
            address, count, expected = owner.block_data(header, stride, limit)
            guards.extend(expected)
            return range(address, address + count * stride, stride)

        def read_selectors(addresses, definition, field):
            offset = next(at for name, at, size, _ in layout.fields(definition) if name == field and size == 2)
            for address in addresses:
                where = address + offset
                raw = owner.process.read(where, 2)
                guards.append((where, raw))
                value, = struct.unpack('<h', raw)
                if value >= 0:
                    used.add(value)

        creature = owner.definitions['creatures']
        header = owner.root + self.offsets['creatures'][0]
        read_selectors(rows(header, creature, block_definition('reach', 'creatures')['max_count']), creature, 'type')
        zone = owner.definitions['designer zones']
        offset, spec = next((at, spec) for name, at, _, spec in layout.fields(zone)
                            if name == 'creature' and spec['type'] == 'block')
        member = layout.child(spec)
        limit = layout.schema['blocks'][spec['definition']]['max_count']
        header = owner.root + self.offsets['designer zones'][0]
        for address in rows(header, zone, block_definition('reach', 'designer zones')['max_count']):
            read_selectors(rows(address + offset, member, limit), member, 'palette index')
        return used, guards

    def refresh(self):
        o = self.owner
        for name, paths in self.paths.items():
            palette = SPECS[name][0]; at, stride = self.offsets[palette]
            addresses, guards = o.block(o.root+at, stride, 32768)
            if len(paths) != len(addresses): raise ValueError('Sapien palette changed outside Blender; reload Live View')
            self.headers[name] = guards
            available = {}
            for index, (path, address) in enumerate(zip(paths, addresses)):
                raw = o.process.read(address, 16); datum = struct.unpack_from('<I', raw, 12)[0]
                if path and datum != 0xffffffff: available[path] = index, datum, guards+[(address, raw)]
            self.available[name] = palette, available
        for listener in self.listeners: listener.palettes_changed()


class Staged:
    def __init__(self, palettes, pending, deadline, *, reuse=None):
        self.palettes = palettes; self.owner = o = palettes.owner
        pending = tuple(pending)
        self.paths = palettes.projected(pending, reuse=reuse)
        self.guards, self.writes, self.replacements = [], [], []
        self.indices = {name: {path: i for i, path in enumerate(paths) if path} for name, paths in self.paths.items()}
        grouped = {}
        for name, path in pending: grouped.setdefault(name, []).append(path)
        p = o.process; scratch = p.sapien_sync_callback+native.SCRATCH
        self.arena = Arena(o, capacity=len(grouped)) if grouped else None
        try:
            for name, paths in grouped.items():
                palette = SPECS[name][0]; offset, stride = palettes.offsets[palette]
                limit = block_definition('reach', palette)['max_count']
                address = o.root+offset; old = p.read(address, 12)
                rows, guards = o.block(address, stride, limit)
                self.guards.extend(guards)
                for at in rows:
                    raw = p.read(at, stride)
                    self.guards.extend((at+i, raw[i:i+64]) for i in range(0, stride, 64))
                replacement = self.arena.allocate(0, stride, old[8:], deadline, limit=limit)
                self.replacements.append((replacement, old))
                slot = replacement.slot
                o.staging.operations([(2, address, slot, 0, 0)], deadline)
                o.staging.operations([(1, slot, len(self.paths[name]), 0, 0)], deadline)
                rows, staged_guards = o.block(slot, stride, limit)
                self.guards.extend(staged_guards)
                for path in paths:
                    group = o.document.api.parse_group_tag(next(g for g, ext in palettes.dependencies.groups.items() if ext == Path(path).suffix[1:]))
                    p.write(scratch+0x800, str(PureWindowsPath(path).with_suffix('')).encode('ascii')+b'\0')
                    o.staging.operations([(9, rows[self.indices[name][path]], group, scratch+0x800, palettes.loaded[path])], deadline)
                self.writes.append((address, old, p.read(slot, 12)))
        except Exception:
            self.close(deadline)
            raise

    def committed(self):
        if self.arena is None: return
        try:
            for replacement, old in self.replacements:
                self.arena.published(replacement, old)
            self.palettes.paths = self.paths
            self.palettes.refresh()
        except Exception:
            # A staging header may still alias a block now owned by the map.
            self.owner.process.sapien_sync_uncertain = True
            raise

    def close(self, deadline):
        if self.arena is not None:
            self.arena.close(deadline)
