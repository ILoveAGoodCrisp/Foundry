"""Synchronize authored light volumes and their targeted runtime instances."""
from dataclasses import replace
from pathlib import Path, PureWindowsPath
import struct
from typing import NamedTuple

from . import sapien_light_native, sapien_sync_native as native
from .sapien_authoring import root_layout
from .sapien_live_scripts import CompiledMemory
from .sapien_objective_tree import PendingEdit
from .sapien_palettes import Dependencies, load_tags
from .sapien_script_point_sets import Staging
from ..tags import scenario_lights as tags
from ..tags import scenario_light_names as names
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags.scenario_resource_layout import references


NONE = 0xffffffff
STALE = 'Sapien light volumes changed outside Blender. Reload Live View and Halo Set Dressing.'
LINKED = 'Merge Light Volumes and reopen Sapien before editing the split lights.'
SIZE = 144
RUNTIME_SIZE = 0xc0
RUNTIME_CAPACITY = 600
LIVE_FIELDS = ('position','rotation','target','shape','flags','lightmap','width','height','fov','falloff','cutoff')


class Rows(NamedTuple):
    header: int
    guards: list
    rows: tuple


def pack_flags(previous, flags, options):
    return ((previous & ~((1<<len(options))-1))
            | sum(1<<i for i, flag in enumerate(options) if flag in flags))


def packed(row, palette, base, name, groups=None):
    data = bytearray(base)
    struct.pack_into('<hh',data,0,tags.index(row,palette) if row else -1,name)
    if row is None:
        return bytes(data)
    struct.pack_into('<6f',data,8,*row.position,*row.rotation)
    struct.pack_into('<h',data,0x44,row.folder)
    device_flags, = struct.unpack_from('<I',data,0x5c)
    links = (row.power_group, row.position_group) if groups is None else groups
    struct.pack_into('<hhI',data,0x58,*links,
                     pack_flags(device_flags,row.device_flags,tags.DEVICE_FLAGS))
    flags, lightmap_flags = struct.unpack_from('<H2xH',data,0x62)
    struct.pack_into('<hHhH10f',data,0x60,tags.SHAPES.index(row.shape),
                     pack_flags(flags,row.flags,tags.LIGHT_FLAGS),tags.LIGHTMAP_MODES.index(row.lightmap),
                     pack_flags(lightmap_flags,row.lightmap_flags,tags.LIGHTMAP_FLAGS),
                     row.half_life,row.lightmap_scale,*row.target,row.width,row.height,row.fov,row.falloff,row.cutoff)
    return bytes(data)


class Lights(CompiledMemory):
    def __init__(self, session, root, source):
        super().__init__(session)
        native.require_ready(self.process)
        self.path = Path(root)/source
        with read_only_tags():
            self.document = ScenarioDocument(self.path,tags_root=root,game='reach',must_exist=True)
        self.current = tags.catalog(self.document)
        self.slots = tuple(r.uid for r in self.current.rows)
        self.name_slots = {r.uid:r.name for r in self.current.rows if r.name >= 0}
        self.name_indices = {r.uid:r.name for r in self.current.rows}
        self.device_links = {r.uid:(r.power_group, r.position_group) for r in self.current.rows}
        self.staging = object.__new__(Staging)
        self.staging.owner = self
        self.staging.strings = {'':0}
        self.dependencies = Dependencies(self.document)
        self.loaded,self.resident = {},set()
        self.group = self.document.api.parse_group_tag('ligh')
        self.disk_snapshot = self.accepted = None
        self.held_resource = False
        if any(group == '*igh' for _, group, _ in references(self.document)):
            try:
                self.verified_blocks()
            except PendingEdit:
                self.held_resource = True

    def read_block(self, name, limit):
        offset,stride = root_layout()[name]
        header = self.root+offset
        pointer,count,guards = self.block_data(header,stride,limit)
        raw = self.process.read(pointer,count*stride) if count else b''
        if raw:
            guards.append((pointer,raw))
        return Rows(header,guards,tuple(raw[i:i+stride] for i in range(0,len(raw),stride)))

    def check_disk(self, before):
        stat = self.path.stat()
        stamp = stat.st_mtime_ns,stat.st_size,before.revision
        if stamp != self.disk_snapshot:
            root = self.document.tags_root
            with read_only_tags(), ScenarioDocument(self.path,tags_root=root,game='reach',must_exist=True) as doc:
                if tags.catalog(doc,before) != before:
                    raise PendingEdit('Lights changed on disk. Reload Halo Set Dressing.')
                folders = doc.tag.root().field('editor folders')
                devices = doc.tag.root().field('device groups')
                self.indices = len(folders.as_block()), len(devices.as_block())
            self.disk_snapshot = stamp

    def verified_blocks(self):
        palette = self.read_block(tags.PALETTE, tags.MAX_PALETTE)
        rows = self.read_block(tags.PLACEMENTS, tags.MAX_PLACEMENTS)
        before = self.current
        if len(palette.rows) != len(before.palette) or len(rows.rows) != len(self.slots):
            raise PendingEdit(STALE)
        by_uid = {r.uid: r for r in before.rows}
        indices = tags.indices(before)
        for uid, raw in zip(self.slots, rows.rows):
            if raw != packed(by_uid.get(uid), indices, raw, self.name_indices.get(uid, -1), self.device_links.get(uid)):
                raise PendingEdit(STALE)
        for entry, raw in zip(before.palette, palette.rows):
            group, token, length, datum = struct.unpack('<4I', raw)
            if length > 255:
                raise PendingEdit(STALE)
            name = self.process.read(self.pointer(token, length+1), length+1)[:-1].decode('ascii') if length else ''
            if entry.path:
                path = tags.tag_path(entry.path)
                if group != self.group or PureWindowsPath(name).as_posix().lower()+'.light' != path:
                    raise PendingEdit(STALE)
                if datum != NONE:
                    self.loaded[path] = datum
        self.check()
        return palette, rows

    def runtime(self, deadline):
        process = self.process
        out = process.sapien_sync_callback+native.SCRATCH+0x600
        self.staging.operations([(21,out,0xa90,0,0)],deadline)
        pointer, = struct.unpack('<Q',process.read(out,8))
        if not 0x10000 <= pointer < 0x7fffffffffff:
            raise PendingEdit('Wait for Sapien’s lighting pool to finish loading.')
        header = process.read(pointer,0x58)
        stride, = struct.unpack_from('<Q',header,0x20)
        count, = struct.unpack_from('<I',header,0x44)
        array, = struct.unpack_from('<Q',header,0x50)
        if stride != RUNTIME_SIZE or not header[0x31] or count > RUNTIME_CAPACITY or array < 0x10000:
            raise PendingEdit('Unexpected Reach lighting pool layout.')
        result = {}
        data = process.read(array,count*stride) if count else b''
        for i in range(count):
            raw = data[i*stride:(i+1)*stride]
            salt,flags,definition,_,index = struct.unpack_from('<HHIIi',raw)
            if salt and flags&1 and definition != NONE and 0 <= index < tags.MAX_PLACEMENTS:
                if index in result:
                    raise PendingEdit('Sapien has more than one instance for a scenario light. Reload Live View.')
                result[index] = (salt<<16)|i,array+i*stride,raw
        return result,[(pointer+0x50,header[0x50:0x58])]

    def lookup(self, index, deadline):
        if not 0 <= index < names.LIMIT:
            raise ValueError('Invalid light name slot')
        return self.staging.operations([(48,index,0,0,0)],deadline)[0]

    def guard_retirement(self, edit, retired, guards):
        if not retired:
            return
        saved = {r.name:r.label for r in edit.before.rows if r.label and self.name_slots.get(r.uid) in retired}
        with read_only_tags(), ScenarioDocument(self.path,tags_root=self.document.tags_root,
                                                game='reach',must_exist=True) as document:
            names.guard_disk(document,saved)
            from ..tags import scenario_script_point_sources as sources
            removed = {label.casefold():None for label in (*retired.values(),*saved.values())}
            sources.stage_renames(document,removed,reference_type='object_name',positions={})
        offset,stride = root_layout()['hs syntax datums']
        pointer,count,more = self.block_data(self.root+offset,stride,65536)
        types = names.scripted_name_types(self.layout.schema)
        def check(address, size):
            if not size:
                return
            payload = self.process.read(address,size)
            for salt,_,kind,flags,_,_,index,_ in struct.iter_unpack('<4H4I',payload):
                if salt and kind in types and flags&21 == 1 and index in retired:
                    raise PendingEdit(f'Live compiled scripts still reference {retired[index]}.')
            guards.append((address,payload))
        check(pointer,count*stride)
        guards.extend(more)
        # The active VM can contain literals compiled after the tag was loaded.
        process = self.process
        at = process.base+0x4770ce0
        pool_pointer = process.read(at,8)
        pool, = struct.unpack('<Q',pool_pointer)
        if pool < 0x10000:
            raise PendingEdit('Wait for the active Sapien script table.')
        header = process.read(pool,0x58)
        size, = struct.unpack_from('<Q',header,0x20)
        count, = struct.unpack_from('<I',header,0x44)
        data, = struct.unpack_from('<Q',header,0x50)
        if size != 24 or not header[0x31] or count > 65536 or data < 0x10000:
            raise PendingEdit('Unexpected Sapien script table layout.')
        check(data,count*size)
        guards.extend(((at,pool_pointer),(pool+0x44,header[0x44:0x48]),(pool+0x50,header[0x50:0x58])))

    def apply(self, edit, deadline, *, device_slots=None):
        self.check()
        if self.held_resource:
            if edit is not None and tags.values(edit.before) != tags.values(edit.after):
                raise PendingEdit(LINKED)
            return ''
        if edit is not None and edit != self.accepted:
            self.check_disk(edit.before)
            try:
                tags.validate(edit, edit.before, self.document.tags_root)
                tags.validate_references(edit, self.indices, device_slots=device_slots)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
            if self.accepted is None and self.current.revision == edit.before.revision:
                old_slots = self.slots
                self.current = tags.catalog(self.document, edit.before)
                self.slots = tuple(r.uid for r in self.current.rows)
                self.name_slots = {r.uid:r.name for r in self.current.rows if r.name >= 0}
                self.name_indices = {new:self.name_indices[old] for old,new in zip(old_slots,self.slots)}
                self.device_links = {new:self.device_links[old] for old,new in zip(old_slots,self.slots)}
        before = self.current
        desired = edit.after if edit is not None else before

        def project(index):
            if index < 0 or device_slots is None:
                return index
            return device_slots[index] if index < len(device_slots) else -1

        group_links = {r.uid:(project(r.power_group), project(r.position_group)) for r in desired.rows}
        if tags.values(before) == tags.values(desired) and group_links == self.device_links:
            self.current = desired
            if edit is not None:
                self.accepted = edit
            return ''

        palette, rows = self.verified_blocks()
        by_uid = {r.uid:r for r in before.rows}

        targets = {row.uid:row for row in desired.rows}
        slots = list(self.slots)
        added = [row.uid for row in desired.rows if row.uid not in self.slots]
        room = tags.MAX_PLACEMENTS-len(slots)
        slots.extend(added[:room])
        vacancies = (i for i,uid in enumerate(slots) if uid not in targets)
        for uid in added[room:]:
            slots[next(vacancies)] = uid
        current_paths = {p.uid:p.path for p in before.palette}
        target_paths = {p.uid:p.path for p in desired.palette}
        def signature(row, paths):
            path = paths.get(row.palette) if row else None
            return (path, *(getattr(row,key) for key in LIVE_FIELDS)) if path else None
        changes = []
        requests = [tags.tag_path(p.path) for p in desired.palette if p.path and current_paths.get(p.uid) != p.path]
        for i,uid in enumerate(slots):
            old = by_uid.get(self.slots[i]) if i < len(self.slots) else None
            new = targets.get(uid)
            prior = signature(old,current_paths)
            wanted = signature(new,target_paths)
            if prior != wanted:
                changes.append((i,new if wanted else None))
                if wanted:
                    requests.append(tags.tag_path(wanted[0]))
        load_tags(self,self.dependencies,requests,deadline,self.loaded,self.resident)
        runtime,more = self.runtime(deadline) if changes else ({},[])
        guards = palette.guards+rows.guards+more
        name_header = self.root + root_layout()[names.TABLE][0]
        current_header = self.process.read(name_header,12)
        name_slots = self.name_slots
        renamed = {r.uid:r.label for r in before.rows if r.label} != {r.uid:r.label for r in desired.rows if r.label}
        target_names = name_table = ()
        if renamed:
            name_table = self.read_block(names.TABLE,names.LIMIT)
            self.load_strings()
            values = tuple((self.text(identifier),kind,index) for identifier,kind,index in
                           (struct.unpack('<Ihh',raw) for raw in name_table.rows))
            try:
                # Draft rows preserve their saved name index until Save. The
                # active row can already have released that index to a tombstone.
                live_before = replace(before,rows=tuple(replace(r,name=self.name_indices[r.uid]) for r in before.rows))
                target_names,name_slots,assigned,retired,_ = names.plan(live_before,desired,values,self.name_slots)
                self.guard_retirement(edit,retired,guards)
            except ValueError as exc:
                raise PendingEdit(str(exc)) from exc
            guards.extend(name_table.guards)
        else:
            assigned = {r.uid:self.name_indices.get(r.uid,r.name) for r in desired.rows}
            guards.append((name_header,current_header))

        records = []
        for i,new in changes:
            handle,address,raw = runtime.get(i,(NONE,0,b''))
            if raw:
                if i >= len(self.slots) or self.slots[i] not in by_uid or raw[0x50:0x54] != b'\xff'*4 or raw[0x5c:0x60] != b'\xff'*4:
                    raise PendingEdit(STALE)
                guards.extend(((address,raw[:2]),(address+4,raw[4:0x10]),(address+0x50,raw[0x50:0x54]),
                               (address+0x5c,raw[0x5c:0x60])))
            mode = (1 | (2 if new.lightmap == 'lightmaps only' else 0)) if new else 0
            records.append((i,handle,mode,NONE))

        p = self.process
        scratch = p.sapien_sync_callback+native.SCRATCH
        detached = []
        def allocate(table,slot,count,stride,*,clone=False):
            original = table.guards[0][1]
            p.write(slot,bytes(8)+original[8:])
            detached.append((slot,original))
            if clone:
                self.staging.operations([(2,table.header,slot,0,0)],deadline)
            self.staging.operations([(1,slot,count,0,0)],deadline)
            pointer,allocated,_ = self.block_data(slot,stride,count)
            if allocated != count:
                raise PendingEdit('Sapien could not stage the light block.')
            return pointer

        try:
            staged_names = current_header
            if renamed:
                slot = scratch+0x420
                pointer = allocate(name_table,slot,len(target_names),8)
                changed_slots = {i for i,entry in enumerate(target_names) if i >= len(values) or entry != values[i]}
                self.staging.intern((target_names[i][0] for i in sorted(changed_slots)),deadline)
                p.write(pointer,b''.join(
                    struct.pack('<Ihh',self.staging.strings[label],kind,index) if i in changed_slots else name_table.rows[i]
                    for i,(label,kind,index) in enumerate(target_names)))
                staged_names = p.read(slot,12)
            palette_header = palette.guards[0][1]
            if before.palette != desired.palette or requests:
                slot = scratch+0x400
                pointer = allocate(palette,slot,len(desired.palette),16)
                for i,palette_entry in enumerate(desired.palette):
                    if palette_entry.path:
                        path = tags.tag_path(palette_entry.path)
                        name = str(PureWindowsPath(palette_entry.path).with_suffix('')).encode('ascii')+b'\0'
                        p.write(scratch+0x800,name)
                        self.staging.operations([(9,pointer+16*i,self.group,scratch+0x800,self.loaded.get(path,NONE))],deadline)
                palette_header = p.read(slot,12)
            slot = scratch+0x410
            pointer = allocate(rows,slot,len(slots),SIZE,clone=bool(rows.rows))
            indices = tags.indices(desired)
            if slots:
                source = p.read(pointer,len(slots)*SIZE)
                payload = bytearray()
                for i,uid in enumerate(slots):
                    raw = source[i*SIZE:(i+1)*SIZE]
                    fresh = i >= len(self.slots) or uid != self.slots[i]
                    if fresh:
                        # The engine initializes nested block headers. Keep
                        # those headers and clear borrowed placement metadata.
                        if struct.unpack_from('<I',raw,0x24)[0]:
                            self.staging.operations([(1,pointer+i*SIZE+0x24,0,0,0)],deadline)
                            raw = p.read(pointer+i*SIZE,SIZE)
                        raw = b'\xff'*4+bytes(0x20)+raw[0x24:0x30]+bytes(0x60)
                    payload.extend(packed(targets.get(uid),indices,raw,assigned.get(uid,-1),group_links.get(uid)))
                p.write(pointer,bytes(payload))

            out = p.sapien_sync_callback+native.LIGHT_DATA
            header = struct.pack('<II',len(records),0)+p.read(slot,12)+palette_header+staged_names
            payload = b''.join(struct.pack('<4I',*record) for record in records)
            p.write(out,header.ljust(sapien_light_native.RECORD_OFFSET,b'\0')+payload)
            result, = native.exchange(self.session,self.expected,guards,(),deadline,operations=((47,out,0,0,0),))
            if result != 1:
                raise PendingEdit('Sapien could not create the light. The previous lights were retained.')
            self.current,self.slots,self.name_slots = desired,tuple(slots),name_slots
            self.name_indices = assigned
            self.device_links = group_links
            if edit is not None:
                self.accepted = edit
            try:
                for slot,original in detached:
                    p.write(slot,original)
            except (OSError,RuntimeError,ValueError):
                p.sapien_sync_uncertain = True
                raise
        finally:
            if detached and not getattr(p,'sapien_sync_uncertain',False):
                self.staging.operations([(1,slot,0,0,0) for slot,_ in detached],deadline)
        return 'Light volumes updated in Sapien.'
