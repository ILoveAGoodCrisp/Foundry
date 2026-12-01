"""Detached environment blocks, published with their compiled BSP projections."""
from copy import deepcopy
import json
from pathlib import PureWindowsPath
import struct

from . import sapien_sync_native as native
from .sapien_objective_tree import Layout, PendingEdit
from .sapien_palettes import Dependencies
from .sapien_clusters import OFFSETS, PROJECTED, tag_address, reference_name
from ..tags import scenario_environment as env, scenario_clusters as tags, scenario_cluster_reconcile as reconcile
from ..tags.backend import read_only_tags
from ..tags.scenario import ScenarioDocument
from ..tags import scenario_environment_references as references
from ..tags import scenario_environment_volumes as volumes
from ..tags import scenario_acoustics as acoustics
from .sapien_environment_palettes import materialize
from . import sapien_acoustic_resources as acoustic_resources


def projection(record, geometry):
    indices = (range(len(geometry['centroids'])) if record['checksum'] == geometry['checksum']
               and len(record['centroids']) == len(geometry['centroids']) else
               reconcile.mapping(record['centroids'], geometry['centroids']))
    values = reconcile.mapped_fields({field: record['fields'][field] for field in OFFSETS},
                                     len(record['centroids']), indices)
    result = []
    for slot in range(len(indices)):
        row = {field: values[field][slot] for field in OFFSETS}
        if row['acoustics'] == -1: row['acoustics'] = record['default']
        result.append(row)
    return result


class Environment:
    def __init__(self, owner, operations):
        self.owner = owner
        self.operations = operations
        self.model = json.loads(owner.initial.model)
        self.native_model = deepcopy(self.model)
        self.initial_model = deepcopy(self.model)
        self.slots = {p: {r['key']: i for i, r in enumerate(rows)} for p, rows in self.model['palettes'].items()}
        if owner.resource is not None:
            # Sapien loads split-resource palettes and cluster rows verbatim.
            loaded = env.snapshot(owner.resource, split=True)
            self.native_model['palettes'] = loaded['palettes']
            self.native_model['clusters'] = {b: loaded['clusters'].get(b,r) for b,r in self.model['clusters'].items()}
            if self.model['clusters'].keys() - loaded['clusters'].keys():
                owner.restriction = 'The split resource has no matching BSP record'
            try:
                self.slots = {p: {r['key']: tags.palette_index(owner.initial,p,i) for i,r in enumerate(rows)}
                              for p,rows in self.model['palettes'].items()}
            except ValueError as exc:
                owner.restriction = str(exc)
        self.environment_bound = False
        self.layout = Layout()
        definition = self.layout.schema['blocks'][self.layout.schema['block']]['struct']
        self.definitions = {name: self.layout.child(spec) for name, _, _, spec in self.layout.fields(definition) if spec['type'] == 'block'}
        self.dependencies = Dependencies(owner.document)
        self.loaded = {}
        self.geometry = {}
        self.revisions = {owner.initial.revision}
        self.guards = self.capture(initial=True)
        self.initial_acoustics = {name: deepcopy(self.native_model[name])
                                  for name in ('acoustics', 'references')}

    def capture(self, *, initial=False):
        o = self.owner
        guards = []
        linked_acoustics = None
        for name in (*env.PALETTES, tags.MAIN):
            offset, stride = o.layout[name]
            rows, more = o.block(o.root+offset, stride, 32768); guards.extend(more)
            for at in rows:
                raw = o.process.read(at, stride)
                guards.extend((at+i, raw[i:i+64]) for i in range(0,stride,64))
                if name == tags.MAIN:
                    for offset,stride in ((0x14,12), *((v,4) for v in OFFSETS.values())):
                        children,more = o.block(at+offset,stride,255); guards.extend(more)
                        guards.extend((child,o.process.read(child,stride)) for child in children)
        for block, rows in self.native_model['references'].items():
            offset, stride = o.layout[block]
            addresses, more = o.block(o.root+offset, stride, 65536); guards.extend(more)
            resolve_acoustics = initial and block in acoustics.BLOCKS
            if not resolve_acoustics and len(addresses) != len(rows):
                raise PendingEdit(f'Loaded {block} differ from the scenario; reload Live View')
            offsets = {n: at for n, at, _, _ in self.layout.fields(self.definitions[block])}
            shapes, selectors = [], []
            for i, at in enumerate(addresses):
                raw = o.process.read(at, stride)
                guards.extend((at+i, raw[i:i+64]) for i in range(0,stride,64))
                live = {field: struct.unpack_from('<h', raw, offsets[field])[0] for field in references.FIELDS[block]}
                if not resolve_acoustics and live != rows[i]:
                    raise PendingEdit(f'Loaded {block} selectors differ from the scenario; reload Live View')
                vertices = []
                if block == acoustics.SECTORS:
                    points,more=o.block(at,12,32);guards.extend(more)
                    for point in points:
                        data = o.process.read(point, 12)
                        guards.append((point, data))
                        if resolve_acoustics:
                            vertices.append(list(struct.unpack('<3f', data)))
                if resolve_acoustics:
                    shapes.append(acoustic_resources.native_row(block, raw, vertices))
                    selectors.append(live)
                if block in volumes.BLOCKS:
                    for offset in (0,12):
                        points,more=o.block(at+offset,20,32);guards.extend(more)
                        guards.extend((p,o.process.read(p,20)) for p in points)
            if resolve_acoustics:
                source = self.native_model['acoustics'][block], rows
                if not acoustic_resources.match(block, source, shapes, selectors):
                    if linked_acoustics is None:
                        presets = self.native_model['palettes'][acoustic_resources.PALETTE]
                        try:
                            linked_acoustics = acoustic_resources.linked(o.document, presets)
                        except (ValueError, OSError, RuntimeError) as exc:
                            raise PendingEdit(str(exc)) from exc
                    source = linked_acoustics.get(block)
                    if source is None or not acoustic_resources.match(block, source, shapes, selectors):
                        raise PendingEdit(f'Loaded {block} differ from the scenario and linked sound resource; reload Live View')
                for record, loaded in zip(source[0], shapes):
                    loaded.update(key=record['key'], native=record['native'])
                self.native_model['acoustics'][block] = shapes
                self.native_model['references'][block] = selectors
        return list(dict(guards).items())

    def geometry_for(self, bsp, record):
        o = self.owner
        signature = tags.fingerprint(o.tags_root/bsp)
        if record['stamp'] and signature != record['stamp']:
            raise PendingEdit('The compiled BSP changed; reload Cluster Data')
        if bsp not in self.geometry or self.geometry[bsp]['stamp'] != signature:
            self.geometry[bsp] = reconcile.compiled(o.tags_root,bsp,signature)
        geometry = self.geometry[bsp]
        if record.get('reconciled') and (record['checksum'] != geometry['checksum'] or record['centroids'] != geometry['centroids']):
            raise PendingEdit('Reconciled cluster metadata differs from the compiled BSP')
        return geometry

    def strings(self, value):
        at = self.owner.process.sapien_sync_callback+native.SCRATCH+0x800
        self.owner.process.write(at,value.encode('ascii')+b'\0')
        return at

    def group(self, path):
        extension = PureWindowsPath(path).suffix[1:]
        return self.owner.document.api.parse_group_tag(next(g for g,e in self.dependencies.groups.items() if e==extension))

    def load(self, paths, deadline):
        paths = set(paths)-self.loaded.keys()
        def resident(path):
            datum = self.operations([(10,self.group(path),self.strings(str(PureWindowsPath(path).with_suffix(''))),0,0)],deadline)[0]
            if datum != 0xffffffff: self.loaded[path] = datum; return True
            return False
        self.dependencies.validate(paths,deadline,resident)
        for path in paths:
            if path in self.loaded: continue
            datum = self.operations([(8,self.group(path),self.strings(str(PureWindowsPath(path).with_suffix(''))),0,0)],deadline)[0]
            if datum == 0xffffffff: raise PendingEdit(f'Sapien could not load {path}; repair the tag and retry the edit')
            self.loaded[path] = datum

    def offsets(self, palette):
        result = {}
        def walk(definition, path=(), offset=0):
            for name,at,size,spec in self.layout.fields(definition):
                if spec['type']=='struct': walk(spec['definition'],(*path,name),offset+at)
                else: result['/'.join((*path,name))] = (offset+at,size)
        walk(self.definitions[palette])
        return result

    def fill_preset(self, palette, address, row, previous, deadline):
        o = self.owner; offsets = self.offsets(palette)
        for f in env.fields(palette):
            value = row['fields'][f.key]
            if previous is not None and previous['fields'][f.key] == value: continue
            offset,size = offsets[f.key]; at=address+offset
            if f.kind == 'tag_reference':
                group = self.group(value) if value else o.document.api.parse_group_tag(next(g for g,e in self.dependencies.groups.items() if e == f.extensions[0]))
                self.operations([(9,at,group,self.strings(str(PureWindowsPath(value).with_suffix('')) if value else ''),self.loaded[value] if value else 0xffffffff)],deadline)
                continue
            if f.kind == 'string_id':
                raw = struct.pack('<I',self.operations([(4,self.strings(value),0,0,0)],deadline)[0])
            elif f.kind.endswith('_enum'): raw = struct.pack('<i',f.options.index(value))
            elif f.kind.endswith('_flags'):
                old = int.from_bytes(o.process.read(at,size),'little')
                bits = (old & ~((1<<len(f.options))-1)) | sum(1<<i for i,s in enumerate(f.options) if s in value)
                raw = bits.to_bytes(size,'little')
            else: raw = struct.pack('<f',value)
            o.process.write(at,raw)  # Detached allocation; never visible to Sapien yet.

    def fill_volumes(self,block,slot,model,deadline):
        o=self.owner;items=model['volumes'][block]
        self.operations([(1,slot,len(items),0,0)],deadline)
        rows,_=o.block(slot,60,100)
        field=volumes.BLOCKS[block][1]
        for i,(at,item) in enumerate(zip(rows,items)):
            for offset,name in zip((0,12),volumes.RINGS):
                self.operations([(1,at+offset,len(item[name]),0,0)],deadline)
                points,_=o.block(at+offset,20,32)
                for address,p in zip(points,item[name]):o.process.write(address,struct.pack('<5f',*p['position'],*p['normal']))
            o.process.write(at+24,struct.pack('<8fh',*(item[n] for n in volumes.SCALARS),*item['center'],item['radius_squared'],model['references'][block][i][field]))

    def fill_acoustics(self,block,slot,model,deadline):
        o=self.owner;items=model['acoustics'][block]
        self.operations([(1,slot,len(items),0,0)],deadline)
        rows,_=o.block(slot,56 if block==acoustics.SECTORS else 68,300)
        for i,(at,item) in enumerate(zip(rows,items)):
            refs=model['references'][block][i]
            if block==acoustics.SECTORS:
                self.operations([(1,at,len(item['points']),0,0)],deadline)
                points,_=o.block(at,12,32)
                for address,point in zip(points,item['points']):o.process.write(address,struct.pack('<3f',*point))
                raw=struct.pack('<8fhh2f',*item['top plane'],*item['bottom plane'],refs['acoustics'],item['folder'],item['height'],item['sink'])
                o.process.write(at+12,raw)
            else:
                raw=struct.pack('<13fhh',*(v for n in acoustics.VECTORS for v in item[n]),*(item[n] for n in acoustics.SCALARS),refs['sample 0'],refs['sample 1'])
                for side in range(2):
                    sector,bsp,cluster=item[f'location {side}']
                    raw+=struct.pack('<hBB',sector,bsp&255,cluster&255)
                o.process.write(at,raw+struct.pack('<h2x',item['folder']))

    def apply(self, edit, deadline):
        o = self.owner; o.check()
        if o.restriction: raise PendingEdit(o.restriction)
        authored = json.loads(edit.model)
        try:
            authored.setdefault('references',deepcopy(self.model['references']))
            authored.setdefault('volumes',deepcopy(self.model['volumes']))
            authored.setdefault('acoustics',deepcopy(self.model['acoustics']))
            env.validate(authored)
            references.same_shape(self.model['references'],authored['references'],skip=(*volumes.BLOCKS,*acoustics.BLOCKS))
            desired, palette_slots = materialize(self.initial_model,self.native_model,self.slots,authored,first=not self.environment_bound)
            acoustic_resources.preserve(self.initial_model, self.initial_acoustics, authored, desired)
            if edit.revision not in self.revisions:
                with read_only_tags(), ScenarioDocument(o.path,tags_root=o.tags_root,game='reach',must_exist=True) as doc:
                    resource,_=tags.open_resource(doc)
                    if tags.catalog(doc,resource).revision != edit.revision: raise ValueError('Cluster settings changed on disk; reload Cluster Data')
                self.revisions.add(edit.revision)
            if desired['clusters'].keys() != self.model['clusters'].keys(): raise ValueError('The scenario BSP records changed; reload Live View')
            changed_records = {bsp for bsp,r in desired['clusters'].items() if env.authored_record(r)!=env.authored_record(self.native_model['clusters'][bsp])}
            changed_palettes = [p for p in env.PALETTES if [r['fields'] for r in desired['palettes'][p]] != [r['fields'] for r in self.native_model['palettes'][p]]]
            changed_references = desired['references'] != self.native_model['references']
            changed_volumes=[b for b in volumes.BLOCKS if volumes.authored(desired['volumes'][b])!=volumes.authored(self.native_model['volumes'][b])
                             or desired['references'][b]!=self.native_model['references'][b]]
            changed_acoustics=[b for b in acoustics.BLOCKS if acoustics.authored(desired['acoustics'][b])!=acoustics.authored(self.native_model['acoustics'][b])
                               or desired['references'][b]!=self.native_model['references'][b]]
            for bsp,r in desired['clusters'].items():
                if r['stamp'] or bsp in changed_records: self.geometry_for(bsp,r)
            if not changed_records and not changed_palettes and not changed_references and not changed_volumes and not changed_acoustics:
                self.model, self.native_model, self.slots = authored, desired, palette_slots
                self.environment_bound = True
                o.accepted=tags.assignment_values(env.visible_catalog(o.initial,authored))
                return ''
            env.check_resources(o.initial, self.model['clusters'] if changed_palettes else changed_records)
            requests = list(env.dependencies(self.native_model,desired))
            retry_rows=set()
            # A newly selected stock preset may itself have failed to load.
            for bsp in changed_records:
                r=desired['clusters'][bsp]
                for f,(_,palette) in tags.FIELDS.items():
                    for index in ([r['default']] if f==tags.DEFAULT_ACOUSTICS else r['fields'][f]):
                        if index>=0 and (palette,index) in o.unavailable:
                            retry_rows.add((palette,index))
                            requests.extend(v for k,v in desired['palettes'][palette][index]['fields'].items()
                                            if v and any(x.key==k and x.kind=='tag_reference' for x in env.fields(palette)))
                            if palette not in changed_palettes: changed_palettes.append(palette)
            for block in (*changed_volumes,*changed_acoustics):
                palette=references.FIELDS[block][next(iter(references.FIELDS[block]))]
                for index in {v for row in desired['references'][block] for v in row.values()}:
                    if index>=0 and (palette,index) in o.unavailable:
                        retry_rows.add((palette,index))
                        requests.extend(desired['palettes'][palette][index]['fields'][f.key] for f in env.fields(palette)
                                        if f.kind=='tag_reference' and desired['palettes'][palette][index]['fields'][f.key])
                        if palette not in changed_palettes:changed_palettes.append(palette)
            self.load(requests,deadline)
        except (ValueError,OSError,RuntimeError) as exc: raise PendingEdit(str(exc)) from exc
        # Detect competing Sapien edits before allocating anything; check again
        # at the single publication boundary after resource loading/staging.
        if len(self.guards)>native.MAX_ROWS:
            raise PendingEdit('This environment exceeds the live transaction limit; save and reload Live View')
        native.exchange(o.session,o.expected,self.guards,[],deadline)
        guards=list(self.guards); writes=[]; slots=[]
        p=o.process; scratch=p.sapien_sync_callback+native.SCRATCH
        try:
            for name in (*changed_palettes, *((tags.MAIN,) if changed_records else ()), *changed_volumes, *changed_acoustics):
                offset,stride=o.layout[name]; address=o.root+offset; old=p.read(address,12)
                slot=scratch+0x400+len(slots)*16
                p.write(slot,bytes(8)+old[8:]);slots.append((slot,old))
                if name not in (*volumes.BLOCKS,*acoustics.BLOCKS):self.operations([(2,address,slot,0,0)],deadline)
                if name in acoustics.BLOCKS:
                    self.fill_acoustics(name,slot,desired,deadline)
                elif name in volumes.BLOCKS:
                    self.fill_volumes(name,slot,desired,deadline)
                elif name != tags.MAIN:
                    before=self.native_model['palettes'][name]; after=desired['palettes'][name]
                    common=len(before)
                    # Native slots only grow during a session. Preserve hidden
                    # fields and renderer identities when authored rows move.
                    self.operations([(1,slot,common,0,0),(1,slot,len(after),0,0)],deadline)
                    rows,_=o.block(slot,stride,128)
                    for i,(at,row) in enumerate(zip(rows,after)):
                        self.fill_preset(name,at,row,before[i] if i<common and (name,i) not in retry_rows else None,deadline)
                else:
                    rows,_=o.block(slot,stride,32)
                    for bsp in changed_records:
                        index=next(b.index for b in o.initial.bsps if tags.key(b.path)==bsp)
                        at=rows[index]; value=desired['clusters'][bsp]
                        if reference_name(o,p.read(at,16),guards)!=bsp.removesuffix('.scenario_structure_bsp'):
                            raise PendingEdit('Loaded cluster BSP order differs; reload Live View')
                        p.write(at+0x10,struct.pack('<i',value['checksum']))
                        p.write(at+0x20,struct.pack('<i',value['default']))
                        count=len(value['centroids'])
                        for offset,stride in ((0x14,12),*((v,4) for v in OFFSETS.values())):
                            self.operations([(1,at+offset,count,0,0)],deadline)
                            children,_=o.block(at+offset,stride,255)
                            field=next((f for f,v in OFFSETS.items() if v==offset),None)
                            for i,child in enumerate(children):
                                p.write(child,struct.pack('<3f',*value['centroids'][i]) if field is None else struct.pack('<h',value['fields'][field][i]))
                writes.append((address,old,p.read(slot,12)))
            bsps,more=o.block(o.root+0x50,0xac,32);guards.extend(more)
            for bsp in changed_records:
                geometry=self.geometry_for(bsp,desired['clusters'][bsp])
                index=next(b.index for b in o.initial.bsps if tags.key(b.path)==bsp)
                ref=p.read(bsps[index],16);guards.append((bsps[index],ref))
                datum=struct.unpack_from('<I',ref,12)[0]
                if datum==0xffffffff:continue
                address,more=tag_address(o,datum,bsp);guards.extend(more)
                checksum=p.read(address+0x30,4);guards.append((address+0x30,checksum))
                if struct.unpack('<i',checksum)[0]!=geometry['checksum']:raise PendingEdit('Loaded compiled BSP changed; reload Live View')
                rows,more=o.block(address+0x138,0x8c,255);guards.extend(more)
                before=projection(self.native_model['clusters'][bsp],geometry);after=projection(desired['clusters'][bsp],geometry)
                if len(rows)!=len(after):raise PendingEdit('Loaded compiled clusters changed; reload Live View')
                for at,a,b in zip(rows,before,after):
                    for f,(offset,fmt) in PROJECTED.items():
                        if a[f]!=b[f]:writes.append((at+offset,struct.pack('<'+fmt,a[f]),struct.pack('<'+fmt,b[f])))
            if changed_references:
                for block, rows in desired['references'].items():
                    if block in (*volumes.BLOCKS,*acoustics.BLOCKS):continue
                    offset, stride = o.layout[block]
                    addresses, more = o.block(o.root+offset,stride,65536); guards.extend(more)
                    if len(addresses) != len(rows):raise PendingEdit('Local environment objects changed; reload Live View')
                    offsets = {n: at for n, at, _, _ in self.layout.fields(self.definitions[block])}
                    for i, (at, row) in enumerate(zip(addresses,rows)):
                        for field, value in row.items():
                            old = self.native_model['references'][block][i][field]
                            if old != value:writes.append((at+offsets[field],struct.pack('<h',old),struct.pack('<h',value)))
            unique=dict(guards)
            if len(unique)+len(writes)>native.MAX_ROWS:raise PendingEdit('Too many environment edits for a live update; save and reload Live View')
            native.exchange(o.session,o.expected,list(unique.items()),writes,deadline)
            for slot,old in slots:p.write(slot,old)
            self.model, self.native_model, self.slots = deepcopy(authored), deepcopy(desired), palette_slots
            self.environment_bound = True
            o.unavailable.difference_update(retry_rows)
            self.guards=self.capture()
            o.accepted=tags.assignment_values(env.visible_catalog(o.initial,authored))
        finally:
            if slots and not getattr(p,'sapien_sync_uncertain',False):
                self.operations([(1,slot,0,0,0) for slot,_ in slots],deadline)
        return ''
