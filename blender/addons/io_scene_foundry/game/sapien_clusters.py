"""Guarded Reach cluster assignments, including the renderer's BSP copy.

Sapien's 499200 postprocess projects scenario presets into BSP clusters.
Camera FX reads the projected byte (B75DA0), while acoustics also reads the
scenario record directly (441F30). Publish both representations together.
Environment authoring stages palette and cluster metadata blocks separately;
compiled BSP files are never modified.
"""
from pathlib import Path
import struct

from .sapien_authoring import Memory, TABLE, root_layout
from .sapien_objective_tree import Layout, PendingEdit
from . import sapien_sync_native as native
from ..tags import scenario_clusters as tags
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resources import _fingerprint

OFFSETS = {'acoustics': 0x24, 'atmospheric properties': 0x30,
           'camera fx properties': 0x3c, 'weather properties': 0x48}
PROJECTED = {'acoustics': (0x1c, 'h'), 'atmospheric properties': (0x19, 'b'),
             'camera fx properties': (0x1a, 'b'), 'weather properties': (0x1b, 'b')}


def values(data):
    return tags.assignment_values(data)


def desired(data, edit):
    """Validate the entire draft before constructing any native writes."""
    result, seen = values(data), set()
    known = {tags.key(b.path) for b in data.bsps}
    for change in edit.changes:
        bsp, cluster, field = change.address
        if bsp not in known or change.address not in result:
            raise PendingEdit('Invalid cluster assignment address')
        if change.address in seen:
            raise PendingEdit('Duplicate cluster assignment in the draft')
        seen.add(change.address)
        count = len(data.main[bsp].fields['acoustics'])
        _, restriction = tags.read_assignment(data, bsp, count, cluster, field)
        if restriction: raise PendingEdit(restriction)
        if change.value not in {i for i, _ in tags.choices(data, field)}:
            raise PendingEdit('Select a preset from the scenario palette')
        if field not in ('acoustics', tags.DEFAULT_ACOUSTICS) and change.value > 127:
            raise PendingEdit('This preset exceeds the engine cluster index range')
        result[change.address] = change.value
    return result


def projected(data, bsp, cluster, field):
    value = data[bsp, cluster, field]
    if field == 'acoustics' and value == -1:
        value = data[bsp, -1, tags.DEFAULT_ACOUSTICS]
    return value


def configuration(document, resource, data):
    """Assignments may change across saves; their indices must keep meaning."""
    fixed = []
    for doc, split in ((document, False), (resource, True)):
        if doc is None: continue
        for _, name in tags.ASSIGNMENTS.values():
            field = doc.tag.root().field(tags.palette_field(name, split))
            if field is not None: fixed.append(_fingerprint(field))
    topology = tuple((bsp, row.checksum, tuple((k, len(v)) for k, v in row.fields.items()))
                     for bsp, row in data.main.items())
    return tags.bsp_bindings(data), tuple(fixed), topology


def tag_address(memory, datum, path, *, tag_group=0x73627370, suffix='.scenario_structure_bsp', label='BSP'):
    """Resolve a salted tag through this verified build's tag table.

    Do not retain addresses across operations. Guards include the page table,
    salted entry, group, loading flags and data token used by tag_get (3D00F0).
    """
    p = memory.process
    guards = []
    def read(at, size):
        if not 0x10000 <= at < 0x00007fffffffffff-size:
            raise PendingEdit(f'The {label} tag is not resident')
        raw = p.read(at, size); guards.append((at, raw)); return raw
    table = struct.unpack('<Q', read(p.base+0x4597a00, 8))[0]
    stride = struct.unpack('<Q', read(table+0x20, 8))[0]
    valid = read(table+0x31, 1)[0]
    count = struct.unpack('<I', p.read(table+0x44, 4))[0]
    array = struct.unpack('<Q', read(table+0x50, 8))[0]
    if not valid or datum == 0xffffffff or not 0 <= (datum & 0xffff) < count <= 65536 or not 48 <= stride <= 4096:
        raise PendingEdit(f'The {label} tag is not resident')
    row = array+(datum & 0xffff)*stride
    salt = struct.unpack('<H', read(row, 2))[0]
    group = struct.unpack('<I', read(row+0x10, 4))[0]
    flags = read(row+0x1c, 1)[0]
    if salt != datum >> 16 or group != tag_group or flags & 0x98:
        raise PendingEdit(f'The loaded {label} identity changed. Reload Live View.')
    if tags.key(p.dropped_tag_name(datum)) != tags.key(path).removesuffix(suffix):
        raise PendingEdit(f'The loaded {label} differs from the Blender draft.')
    token = struct.unpack('<I', read(row+0x2c, 4))[0]
    page = struct.unpack('<Q', read(p.base+TABLE+(token >> 28)*8, 8))[0]
    return (page+token*4) & 0xffffffffffffffff, guards


def reference_name(memory, raw, guards, *, group=0x73627370, label='cluster BSP'):
    actual_group, token, length, _ = struct.unpack('<4I', raw)
    if actual_group != group or not 0 < length < 256:
        raise PendingEdit(f'Invalid {label} reference')
    at = memory.process.base+TABLE+(token >> 28)*8
    page = memory.process.read(at, 8); guards.append((at, page))
    pointer = (struct.unpack('<Q', page)[0]+token*4) & 0xffffffffffffffff
    if not 0x10000 <= pointer < 0x00007fffffffffff-length-1:
        raise PendingEdit(f'Invalid {label} name address')
    name = memory.process.read(pointer, length+1)
    for offset in range(0, len(name), 64): guards.append((pointer+offset, name[offset:offset+64]))
    if name[-1] != 0: raise PendingEdit(f'Invalid {label} name')
    return tags.key(name[:-1].decode('ascii'))


def references(layout, definition, row, offset=0):
    for name, at, _, spec in layout.fields(definition):
        if spec['type'] == 'tag_reference':
            value = row.field(name).value
            if value and value[1]: yield offset+at, value[1]
        elif spec['type'] == 'struct':
            yield from references(layout, spec['definition'], row.field(name).as_struct(), offset+at)


class Clusters(Memory):
    def __init__(self, session, tags_root, source, objectives=None):
        super().__init__(session)
        if tags.key(source).removesuffix('.scenario') != tags.key(self.expected[1][0]):
            raise ValueError('Cluster assignments belong to another scenario')
        self.path, self.tags_root = Path(tags_root)/source, Path(tags_root)
        with read_only_tags():
            self.document = ScenarioDocument(self.path, tags_root=tags_root, game='reach', must_exist=True)
            try: resource, _ = tags.open_resource(self.document)
            except (OSError, ValueError, RuntimeError) as exc:
                resource = None
                self.restriction = f'Cluster resource unavailable: {exc}'
            else: self.restriction = ''
            self.resource = resource
            self.initial = tags.catalog(self.document, resource, self.restriction)
            self.configuration = configuration(self.document, resource, self.initial)
        self.baselines = {self.initial.revision: self.initial}
        self.accepted = values(self.initial)
        self.validated = {}
        self.layout = root_layout()
        self.palette_guards, self.unavailable = {}, set()
        layout = Layout()
        root_type = layout.schema['blocks'][layout.schema['block']]['struct']
        definitions = {name: layout.child(spec) for name, _, _, spec in layout.fields(root_type) if spec['type'] == 'block'}
        for palette in self.initial.palettes:
            offset, stride = self.layout[palette]
            rows, guards = self.block(self.root+offset, stride, 32768)
            source = self.resource or self.document
            stored = tags.block(source.tag.root(), tags.palette_field(palette, self.resource is not None))
            if len(rows) != len(stored):
                self.restriction = 'Loaded cluster palettes differ; reload Live View'
                continue
            for i, (at, row) in enumerate(zip(rows, stored)):
                raw = self.process.read(at, stride)
                guards.extend((at+j, raw[j:j+64]) for j in range(0, stride, 64))
                for location, _ in references(layout, definitions[palette], row):
                    if struct.unpack_from('<I', raw, location+12)[0] == 0xffffffff:
                        self.unavailable.add((palette, i))
            self.palette_guards[palette] = guards
        self.environment = None
        if objectives is not None:
            from .sapien_environment import Environment
            try:
                self.environment = Environment(self, objectives.tree.operations)
            except PendingEdit as exc:
                self.restriction = str(exc)

    def baseline(self, revision):
        if revision not in self.baselines:
            with read_only_tags(), ScenarioDocument(self.path, tags_root=self.tags_root, game='reach', must_exist=True) as doc:
                resource, _ = tags.open_resource(doc)
                data = tags.catalog(doc, resource)
                if not data.matches_revision(revision):
                    raise PendingEdit('Cluster settings changed on disk; reload Cluster Data')
                if configuration(doc, resource, data) != self.configuration:
                    raise PendingEdit('BSPs or cluster palettes changed; reload Live View')
                self.baselines[revision] = data
        return self.baselines[revision]

    def validate_files(self, changes):
        pending = []
        stamps = {}
        signatures = {}
        for change in changes:
            key = tags.key(change.bsp)
            if key in stamps and stamps[key] != change.stamp:
                raise PendingEdit('Cluster edits use different revisions of the same BSP')
            stamps[key] = change.stamp
            path = (self.tags_root/change.bsp).resolve()
            stat = path.stat()
            signature = change.stamp, stat.st_size, stat.st_mtime_ns
            signatures[key] = signature
            if self.validated.get(key) != signature:
                pending.append(change)
        if pending:
            counts = tags.compiled_counts(self.document, pending, verify_checksum=True)
            for change in pending:
                key = tags.key(change.bsp)
                if counts[key][0] != len(self.initial.main[key].fields['acoustics']):
                    raise PendingEdit('Compiled clusters differ from the loaded scenario')
                stat = (self.tags_root/change.bsp).stat()
                if signatures[key] != (change.stamp, stat.st_size, stat.st_mtime_ns):
                    raise PendingEdit('The compiled BSP changed while validating the edits')
                self.validated[key] = signatures[key]

    def apply(self, edit, deadline):
        self.check()
        if edit.model:
            if self.environment is None:
                raise PendingEdit(self.restriction or 'Reload Sapien Live View to enable environment authoring')
            return self.environment.apply(edit, deadline)
        try:
            data = self.baseline(edit.revision)
            wanted = desired(data, edit)
            self.validate_files(edit.changes)
        except (OSError, RuntimeError, ValueError) as exc:
            raise PendingEdit(str(exc)) from exc
        changed = {key for key, value in wanted.items() if self.accepted.get(key) != value}
        if not changed: return ''
        if self.restriction: raise PendingEdit(self.restriction)
        # Save can coalesce a draft before its first live sample. Validate
        # newly adopted/undone baselines too, including currently unloaded BSPs.
        try:
            touched = []
            for bsp in {key[0] for key in changed}:
                previous = self.validated.get(bsp)
                stamp = previous[0] if previous else tags.fingerprint(self.tags_root/bsp)
                touched.append(tags.Change(bsp, stamp, -1, tags.DEFAULT_ACOUSTICS, -1))
            self.validate_files(touched)
        except (OSError, ValueError, RuntimeError) as exc:
            raise PendingEdit(str(exc)) from exc
        guards, writes = [], []
        records, more = self.block(self.root+0x558, 0x54, 32); guards.extend(more)
        bsps, more = self.block(self.root+0x50, 0xac, 32); guards.extend(more)
        by_path = {tags.key(b.path): b for b in data.bsps}
        for bsp in {key[0] for key in changed}:
            index = by_path[bsp].index
            if not index < len(records) or not index < len(bsps):
                raise PendingEdit('Loaded cluster records differ from the scenario')
            row = records[index]
            raw = self.process.read(row, 20)
            ref = self.process.read(bsps[index], 16)
            guards.extend(((row, raw), (bsps[index], ref)))
            expected_name = bsp.removesuffix('.scenario_structure_bsp')
            if (reference_name(self, raw[:16], guards) != expected_name or reference_name(self, ref, guards) != expected_name
                    or struct.unpack_from('<i', raw, 16)[0] != data.main[bsp].checksum):
                raise PendingEdit('Loaded BSP checksum or reference differs from the cluster draft')
            datum = struct.unpack_from('<I', ref, 12)[0]
            count = len(data.main[bsp].fields['acoustics'])
            clusters = []
            if datum != 0xffffffff:
                address, more = tag_address(self, datum, by_path[bsp].path); guards.extend(more)
                checksum = self.process.read(address+0x30, 4); guards.append((address+0x30, checksum))
                if struct.unpack('<i', checksum)[0] != data.main[bsp].checksum:
                    raise PendingEdit('Compiled BSP checksum differs from the scenario')
                clusters, more = self.block(address+0x138, 0x8c, 255); guards.extend(more)
                if len(clusters) != count: raise PendingEdit('Loaded BSP cluster count differs from the scenario')
            fields = {}
            for field, offset in OFFSETS.items():
                fields[field], more = self.block(row+offset, 4, 255); guards.extend(more)
                if len(fields[field]) != count or len(data.main[bsp].fields[field]) != count:
                    raise PendingEdit('Loaded cluster counts differ from the scenario')
            for key in sorted(k for k in changed if k[0] == bsp):
                _, cluster, field = key
                _, restriction = tags.read_assignment(data, bsp, count, cluster, field)
                if restriction: raise PendingEdit(restriction)
                at = row+0x20 if field == tags.DEFAULT_ACOUSTICS else fields[field][cluster]
                fmt = '<i' if field == tags.DEFAULT_ACOUSTICS else '<h'
                writes.append((at, struct.pack(fmt, self.accepted[key]), struct.pack(fmt, wanted[key])))
            # Default acoustics affects every cluster that inherits it. All
            # projections share the same transaction as their scenario source.
            for i, at in enumerate(clusters):
                for field, (offset, fmt) in PROJECTED.items():
                    before, after = projected(self.accepted, bsp, i, field), projected(wanted, bsp, i, field)
                    if before != after:
                        writes.append((at+offset, struct.pack('<'+fmt, before), struct.pack('<'+fmt, after)))
        # Guard palette rows as well as their headers. A concurrent Sapien
        # palette edit must never silently change what Blender's index means.
        for field in {key[2] for key in changed}:
            palette = tags.FIELDS[field][1]
            guards.extend(self.palette_guards[palette])
            for index in {wanted[k] for k in changed if tags.FIELDS[k[2]][1] == palette and wanted[k] >= 0}:
                if (palette, index) in self.unavailable:
                    raise PendingEdit('This preset has unresolved dependencies; fix its tags and reload Live View')
        unique = {}
        for at, raw in guards:
            if at in unique and unique[at] != raw:
                raise PendingEdit('Cluster data changed while reading; retry the edit')
            unique[at] = raw
        if len(unique)+len(writes) > native.MAX_ROWS:
            raise PendingEdit('Too many cluster changes for one live update; save and reload Live View')
        native.exchange(self.session, self.expected, list(unique.items()), writes, deadline)
        self.accepted = wanted
        return ''
