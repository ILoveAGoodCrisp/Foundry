"""Scenario environment presets and detached cluster authoring snapshots."""
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
import json
import math
from pathlib import Path, PureWindowsPath

from . import scenario_clusters as clusters
from . import scenario_environment_references as references
from . import scenario_environment_volumes as volumes
from . import scenario_acoustics as acoustics
from .backend import TagDocument, read_only_tags, group_names, PROFILES
from .scenario_markers import scenario_schema, field_name

PALETTES = tuple(dict.fromkeys(p for _, p in clusters.ASSIGNMENTS.values()))


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class Field:
    path: tuple
    kind: str
    options: tuple = ()
    extensions: tuple = ()

    @property
    def key(self): return '/'.join(self.path)

    @property
    def property(self):
        return 'env_' + str(FIELD_KEYS.index(self.key))


@lru_cache(None)
def fields(palette):
    schema = scenario_schema('reach')
    root = schema['structs'][schema['blocks'][schema['block']]['struct']]
    spec = next(f for f in root['fields'] if field_name(f.get('name')) == palette)
    result = []
    def walk(definition, path=()):
        for spec in schema['structs'][definition]['fields']:
            name, kind = field_name(spec.get('name')), spec['type']
            address = (*path, name)
            if kind == 'struct': walk(spec['definition'], address)
            elif kind in {'string_id','real','real_fraction','long_enum','long_flags','byte_flags','tag_reference'}:
                options = tuple(schema['enums_flags'][spec['definition']]['options']) if kind.endswith(('_enum','_flags')) else ()
                extensions = ()
                if kind == 'tag_reference':
                    extensions = {'atmosphere': ('atmosphere_fog',), 'cluster camera_fx tag': ('camera_fx_settings',),
                        'rain': ('rain_definition',), 'sound environment': ('sound_environment',),
                        'entry sound': ('sound', 'sound_looping'),
                        'exit sound': ('sound', 'sound_looping')}.get(name, ('sound_looping',))
                result.append(Field(address, kind, options, extensions))
    walk(schema['blocks'][spec['definition']]['struct'])
    return tuple(result)


FIELD_KEYS = tuple(dict.fromkeys(f.key for palette in PALETTES for f in fields(palette)))


def tag_field(row, path):
    for name in path[:-1]: row = row.field(name).as_struct()
    return row.field(path[-1])


def snapshot(document, *, split=False):
    presets = {}
    for palette in PALETTES:
        entries = []
        for i, row in enumerate(clusters.block(document.tag.root(), clusters.palette_field(palette,split))):
            values = {}
            for field in fields(palette):
                f = tag_field(row, field.path)
                value = f.value
                if field.kind.endswith('_flags'): value = sorted(value)
                if field.kind == 'tag_reference':
                    parent = row
                    for name in field.path[:-1]: parent = parent.field(name).as_struct()
                    ref = document.reference(parent, field.path[-1])
                    value = ref.RelativePathWithExtension.replace('\\','/') if ref else ''
                values[field.key] = value
            entries.append(dict(key=f'{palette}:{i}', native=i, fields=values))
        presets[palette] = entries
    records = {}
    for bsp, row in clusters.indexed_rows(document, clusters.SPLIT if split else clusters.MAIN).items():
        records[bsp] = dict(checksum=clusters.read_value(row,'bsp checksum'),
            centroids=[[getattr(clusters.read_value(c,'centroid'),axis) for axis in 'xyz'] for c in clusters.block(row,'cluster centroids')],
            default=clusters.read_value(row,clusters.DEFAULT_ACOUSTICS),
            fields={f:[clusters.read_value(e,'type') for e in clusters.block(row,f)] for f in clusters.ASSIGNMENTS},
            stamp='', reconciled=False)
    result=dict(palettes=presets, clusters=records, references=references.snapshot(document) if not split else {})
    if not split:
        result['volumes']=volumes.snapshot(document)
        result['acoustics']=acoustics.snapshot(document)
        result['acoustic_bsps']=[clusters.key(ref.RelativePathWithExtension) if (ref:=document.reference(row,'structure bsp')) else ''
                                 for row in clusters.block(document.tag.root(),'structure bsps')]
    return result


def new_values(palette, name):
    result = {}
    for f in fields(palette):
        result[f.key] = ([] if f.kind.endswith('_flags') else f.options[0] if f.options else
                         '' if f.kind in {'tag_reference','string_id'} else 0.)
    result['name'] = name
    return result


def validate(model):
    references.validate(model)
    volumes.validate(model)
    acoustics.validate(model)
    if set(model['palettes']) != set(PALETTES): raise ValueError('Invalid environment palette categories')
    schema = scenario_schema('reach')
    root = schema['structs'][schema['blocks'][schema['block']]['struct']]
    definitions = {field_name(f.get('name')):f for f in root['fields'] if f['type']=='block'}
    keys = set()
    for palette, rows in model['palettes'].items():
        maximum = min(128, schema['blocks'][definitions[palette]['definition']]['max_count'])
        if len(rows)>maximum: raise ValueError(f'The {palette} is full ({maximum} presets)')
        for row in rows:
            if not row['key'] or row['key'] in keys: raise ValueError('Duplicate environment preset identity')
            keys.add(row['key'])
            if set(row['fields']) != {f.key for f in fields(palette)}: raise ValueError('Invalid environment preset fields')
            for f in fields(palette):
                value = row['fields'][f.key]
                if f.kind == 'string_id':
                    if not isinstance(value,str) or not value.isascii() or len(value)>127 or any(ord(c)<32 for c in value):
                        raise ValueError('Preset names require at most 127 ASCII characters')
                elif f.kind == 'tag_reference':
                    if not isinstance(value,str): raise ValueError('Invalid preset tag reference')
                    if value:
                        path = PureWindowsPath(value)
                        if path.drive or path.root or '..' in path.parts or any(c in value for c in '\0\r\n<>:"|?*'):
                            raise ValueError('Choose a preset tag inside the project tags folder')
                        if path.suffix[1:] not in f.extensions: raise ValueError(f'{f.path[-1]} requires {", ".join(f.extensions)}')
                        if not value.isascii() or len(str(path.with_suffix('')))>=256: raise ValueError('Preset tag path is too long')
                elif f.kind.endswith('_flags'):
                    if not isinstance(value,list) or len(set(value))!=len(value) or any(v not in f.options for v in value):
                        raise ValueError('Invalid preset flags')
                elif f.kind.endswith('_enum'):
                    if value not in f.options: raise ValueError('Invalid preset option')
                elif not isinstance(value,(int,float)) or not math.isfinite(value) or abs(value)>3.4028234663852886e38:
                    raise ValueError('Preset values must fit a finite engine float')
                elif (f.kind=='real_fraction' and not 0<=value<=1 or
                      f.path[-1] in {'cutoff distance','interpolation time','inherent bloom','bloom intensity'} and value<0):
                    raise ValueError(f'Invalid {f.path[-1]}')
            v = row['fields']
            if palette=='camera fx palette':
                if 'override exposure bounds' in v['flags'] and v['exposure min']>v['exposure max']:
                    raise ValueError('Exposure minimum must not exceed maximum')
                if 'force auto-exposure' in v['flags'] and not .0001<=v['forced auto-exposure screen brightness']<=1:
                    raise ValueError('Auto-exposure brightness must be between 0.0001 and 1')
    for bsp, row in model['clusters'].items():
        count=len(row['centroids'])
        if not 0<=count<=255 or any(len(c)!=3 or not all(math.isfinite(v) for v in c) for c in row['centroids']):
            raise ValueError('Invalid cluster centroids')
        for f, (_,palette) in clusters.FIELDS.items():
            values = [row['default']] if f==clusters.DEFAULT_ACOUSTICS else row['fields'][f]
            if f!=clusters.DEFAULT_ACOUSTICS and (len(values)>255 or row.get('reconciled') and len(values)!=count):
                raise ValueError('Cluster assignment counts differ')
            if any(type(v) is not int or not -1<=v<len(model['palettes'][palette]) for v in values):
                raise ValueError('A cluster references a missing environment preset')


def visible_catalog(base, model):
    from dataclasses import replace
    main = {bsp:clusters.Assignments(r['checksum'],r['default'],{f:tuple(v) for f,v in r['fields'].items()})
            for bsp,r in model['clusters'].items()}
    names = {p:tuple(r['fields']['name'] for r in rows) for p,rows in model['palettes'].items()}
    labels = {p:tuple((r['fields']['name'] or next((Path(v).stem for k,v in r['fields'].items()
                       if isinstance(v,str) and '.' in v), 'Preset'))+f' [{i}]' for i,r in enumerate(rows)) for p,rows in model['palettes'].items()}
    # The detached model has already mapped split records into scenario slots.
    return replace(base,main=main,palettes=names,labels=labels,split=None)


def overlay(model, changes):
    result=deepcopy(model)
    seen=set()
    for change in changes:
        if change.address in seen: raise ValueError('Duplicate cluster assignment')
        seen.add(change.address)
        bsp,index,field=change.address
        row=result['clusters'][bsp];row['stamp']=change.stamp
        if field==clusters.DEFAULT_ACOUSTICS:
            if index!=-1: raise ValueError('Invalid default acoustics address')
            row['default']=change.value
        else:
            if field not in clusters.ASSIGNMENTS or not 0<=index<len(row['fields'][field]): raise ValueError('Invalid cluster address')
            row['fields'][field][index]=change.value
    return result


def apply_preset(document, row, palette, values):
    for f in fields(palette):
        field=tag_field(row,f.path);value=values[f.key]
        if f.kind=='tag_reference':
            # Already validated project-relative names may pass through a
            # read-only project junction. Store that name, not its resolved
            # physical location in a different kit.
            ref=None
            if value:
                path=PureWindowsPath(value)
                names=group_names(str(document.definitions/PROFILES['reach']/'_meta.json'))
                group=next(g for g,ext in names.items() if ext==path.suffix[1:])
                ref=(document.api.parse_group_tag(group),str(path.with_suffix('')))
            field.set(ref)
        elif f.kind.endswith('_flags'):
            for flag in f.options:field.set_flag(flag,flag in value)
        else:field.set(value)


def dependencies(before, after):
    for palette, rows in after['palettes'].items():
        old = {r['key']:r for r in before['palettes'][palette]}
        for row in rows:
            for f in fields(palette):
                value=row['fields'][f.key]
                if f.kind=='tag_reference' and value and value!=old.get(row['key'],{}).get('fields',{}).get(f.key):
                    yield value


def resize_copy(document, palette, desired, *, split=False):
    """Rebuild a detached tag block, preserving hidden fields of saved rows."""
    from .scenario_resources import _copy_struct
    old=document.api.TagFile.read_from_bytes(document.tag.write_to_bytes())
    name=clusters.palette_field(palette,split)
    source=clusters.block(old.root(),name)
    rows=clusters.block(document.tag.root(),name);rows.clear()
    for item in desired:
        i=rows.add();index=item.get('native',-1)
        if 0<=index<len(source):_copy_struct(source[index],rows[i])
        apply_preset(document,rows[i],palette,item['fields'])


def write_record(document, row, values, indices=None):
    row.field('bsp checksum').set(values['checksum'])
    def mapped(field,value):
        return indices[clusters.FIELDS[field][1]][value] if indices is not None and value>=0 else value
    row.field(clusters.DEFAULT_ACOUSTICS).set(mapped(clusters.DEFAULT_ACOUSTICS,values['default']))
    points=clusters.block(row,'cluster centroids');points.clear()
    for point in values['centroids']:
        i=points.add();f=points[i].field('centroid');f.set(type(f.value)(*point))
    for field,values in values['fields'].items():
        rows=clusters.block(row,field);rows.clear()
        for value in values:rows[rows.add()].field('type').set(mapped(field,value))


def authored_record(row):
    return {k:row[k] for k in ('checksum','centroids','default','fields')}


def check_resources(data, paths):
    if data.restriction: raise ValueError(data.restriction)
    if data.split is None:return
    for bsp in paths:
        row=data.main[bsp]
        for field in clusters.FIELDS:
            count=0 if field==clusters.DEFAULT_ACOUSTICS else len(row.fields[field])
            for index in ([-1] if field==clusters.DEFAULT_ACOUSTICS else range(count)):
                _,reason=clusters.read_assignment(data,bsp,count,index,field)
                if reason:raise ValueError(reason)


def check_external_indices(document, model):
    schema=scenario_schema('reach')
    definition=schema['blocks'][schema['block']]['struct']
    root=schema['structs'][definition]
    limits={f['definition']:len(model['palettes'][field_name(f.get('name'))]) for f in root['fields']
            if f['type']=='block' and field_name(f.get('name')) in PALETTES}
    relevant={name for name,definition in schema['structs'].items() if any(
        'block_index' in f['type'] and f.get('definition') in limits for f in definition['fields'])}
    # Resolve the schema graph once; do not traverse unrelated placement,
    # script or pathfinding rows when undo removes an environment preset.
    def child(spec):
        kind=spec['type']
        if kind=='struct':return spec['definition']
        if kind in {'block','array'}:return schema['blocks' if kind=='block' else 'arrays'][spec['definition']]['struct']
    while True:
        parents={name for name,d in schema['structs'].items() if any(child(f) in relevant for f in d['fields'])}
        newer=relevant|parents
        if newer==relevant:break
        relevant=newer
    def walk(row,definition,top=False):
        for spec in schema['structs'][definition]['fields']:
            name=field_name(spec.get('name'));kind=spec['type']
            if top and name in (clusters.MAIN,*PALETTES):continue
            if not name:continue
            field=row.field(name)
            if field is None:continue
            if 'block_index' in kind and spec.get('definition') in limits:
                if field.value>=limits[spec['definition']]:raise ValueError('An acoustic sector or environment volume still uses this preset; keep it until those references are removed')
            elif kind=='struct' and spec['definition'] in relevant:walk(field.as_struct(),spec['definition'])
            elif kind in {'block','array'} and child(spec) in relevant:
                definition = schema['blocks' if kind=='block' else 'arrays'][spec['definition']]['struct']
                for entry in field.as_block() if kind=='block' else field.as_array():walk(entry,definition)
    walk(document.tag.root(),definition,True)


def stage(document, edit):
    from .scenario_cluster_reconcile import verify
    import time
    resource,stamp=clusters.open_resource(document)
    base=clusters.catalog(document,resource)
    if not base.matches_revision(edit.revision):raise ValueError('Cluster settings changed on disk; reload Cluster Data')
    desired=json.loads(edit.model);validate(desired)
    before=snapshot(document)
    if desired['clusters'].keys()!=before['clusters'].keys():raise ValueError('The scenario BSP records changed; reload Cluster Data')
    desired.setdefault('references',deepcopy(before['references']))
    desired.setdefault('volumes',deepcopy(before['volumes']))
    desired.setdefault('acoustics',deepcopy(before['acoustics']))
    desired['acoustic_bsps']=before['acoustic_bsps']
    acoustics.rebuild(desired,document.tags_root,before)
    references.validate(desired)
    volumes.validate(desired)
    references.same_shape(before['references'],desired['references'],skip=(*volumes.BLOCKS,*acoustics.BLOCKS))
    touched={bsp:r for bsp,r in desired['clusters'].items() if authored_record(r)!=authored_record(before['clusters'][bsp])}
    palette_edits=any([r['fields'] for r in desired['palettes'][p]]!=[r['fields'] for r in before['palettes'][p]] for p in PALETTES)
    check_resources(base, before['clusters'] if palette_edits else touched)
    for bsp,row in touched.items():
        if not row['stamp']:raise ValueError('Reload the compiled BSP before editing its cluster records')
        if clusters.fingerprint(document.tags_root/bsp)!=row['stamp']:raise ValueError('The compiled BSP changed; reload Cluster Data')
        if row.get('reconciled'):verify(document.tags_root,bsp,row)
    old_refs={v for palette,rows in before['palettes'].items() for row in rows for f in fields(palette)
              if f.kind=='tag_reference' and (v:=row['fields'][f.key])}
    requested=set(dependencies(before,desired))-old_refs
    if requested:
        from ..game.sapien_palettes import Dependencies
        Dependencies(document).validate(requested,time.monotonic()+60)
    # Sapien replaces the main palettes with the split resource on load. Keep
    # authored indices identical, retaining foreign presets after that prefix.
    count=len(touched)
    count+=references.stage(document,before['references'],desired['references'],skip=(*volumes.BLOCKS,*acoustics.BLOCKS))
    count+=volumes.stage(document,before,desired)
    count+=acoustics.stage(document,before,desired)
    if resource:
        from . import scenario_environment_resources
        count+=scenario_environment_resources.stage(before,desired,resource,base)
    for palette,rows in desired['palettes'].items():
        old=before['palettes'][palette]
        changed=len(rows)!=len(old) or any(a['fields']!=b['fields'] for a,b in zip(rows,old))
        if changed:
            resize_copy(document,palette,rows);count+=1
    main=clusters.indexed_rows(document,clusters.MAIN)
    split=clusters.indexed_rows(resource,clusters.SPLIT) if resource else None
    for bsp,row in touched.items():
        if split is not None and bsp not in split:raise ValueError('The split resource has no matching BSP record')
        write_record(document,main[bsp],row)
        if split is not None:write_record(resource,split[bsp],row)
    # Palette edits can change resource indices even when a cluster's authored
    # selection stays the same (e.g. undo followed by a different new preset).
    if resource and count:
        for bsp,row in desired['clusters'].items():
            if bsp in touched:continue
            for field in clusters.FIELDS:
                values=[row['default']] if field==clusters.DEFAULT_ACOUSTICS else row['fields'][field]
                for i,value in enumerate(values):
                    index=-1 if field==clusters.DEFAULT_ACOUSTICS else i
                    clusters.assignment_field(split[bsp],index,field).set(value)
    saved=deepcopy(desired)
    for rows in saved['palettes'].values():
        for i,row in enumerate(rows):row['native']=i
    for rows in (*saved['volumes'].values(),*saved['acoustics'].values()):
        for i,row in enumerate(rows):row['native']=i
    return clusters.Saved(clusters.catalog(document,resource),count,resource,stamp,encode(saved))
