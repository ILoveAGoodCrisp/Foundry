"""Author Reach's placed lights and their .light palette."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from math import pi
from pathlib import PureWindowsPath

from .scenario_ai import block, value
from .scenario_navigation import f32, set_position, vector
from .scenario_players import path as validate_tag_path
from .scenario_resources import _fingerprint
from . import scenario_light_names as names
from .scenario_palette_placements import Catalog, Edit, Palette, Saved, index, indices, values


PALETTE = 'light volumes palette'
PLACEMENTS = 'light volumes'
EXTENSION = 'light'
MAX_PALETTE = 256
MAX_PLACEMENTS = 500
SHAPES = ('sphere', 'frustum')
LIGHTMAP_MODES = ('use light tag setting', 'dynamic only', 'dynamic with lightmaps', 'lightmaps only')
LIGHT_FLAGS = ('custom geometry', 'unused', 'cinematic_only')
DEVICE_FLAGS = ('initially open (1.0)', 'initially off (0.0)', 'can change only once',
                'position reversed', 'not usable from any side', 'closes without power')
LIGHTMAP_FLAGS = ('unused',)


@dataclass(frozen=True)
class Light:
    uid: str
    palette: str
    position: tuple
    rotation: tuple
    target: tuple
    shape: str = 'sphere'
    flags: tuple = ()
    lightmap: str = 'use light tag setting'
    lightmap_flags: tuple = ()
    half_life: float = 0.
    lightmap_scale: float = 0.
    width: float = 1.
    height: float = 1.
    fov: float = 1.0471975803375244
    falloff: float = .44140625
    cutoff: float = 5.
    name: int = -1
    folder: int = -1
    power_group: int = -1
    position_group: int = -1
    device_flags: tuple = ()
    label: str = ''


PROPERTIES = {'shape': 'type', 'lightmap': 'lightmap type', 'half_life': 'lightmap half life',
              'lightmap_scale': 'lightmap light scale', 'width': 'width', 'height': 'height scale',
              'fov': 'field of view', 'falloff': 'falloff distance', 'cutoff': 'cutoff distance'}


def encode(model):
    return json.dumps(asdict(model), separators=(',', ':'))


def decode(text):
    data = json.loads(text)
    rows = [Light(**{**r, **{k: tuple(r[k]) for k in (
        'position', 'rotation', 'target', 'flags', 'lightmap_flags', 'device_flags')}}) for r in data['rows']]
    return Catalog(data['revision'], tuple(Palette(**p) for p in data['palette']), tuple(rows))


def tag_path(path):
    return PureWindowsPath(validate_tag_path(path, EXTENSION)).as_posix()


def enabled(row, field):
    return tuple(value(row, field))


def catalog(document, identities=None):
    root = document.tag.root()
    stamp = sha256(b''.join(_fingerprint(root.field(n)) for n in (PALETTE, PLACEMENTS)))
    prior_palette = identities.palette if identities else ()
    prior_rows = identities.rows if identities else ()
    palette = tuple(Palette(prior_palette[i].uid if i < len(prior_palette) else f'palette:{i}',
                            ref.RelativePathWithExtension.replace('\\', '/') if (ref := document.reference(row, 'name')) else '')
                    for i, row in enumerate(block(root, PALETTE)))
    rows = []
    names_table = names.read_names(root)
    for i, row in enumerate(block(root, PLACEMENTS)):
        choice = value(row, 'type')
        obj, device, light = (row.field(k).as_struct() for k in ('object data', 'device data', 'light data'))
        angles = value(obj, 'rotation')
        slot = value(row, 'name')
        label = names_table[slot][0] if 0 <= slot < len(names_table) else ''
        if label:
            stamp.update(repr((slot, names_table[slot])).encode('utf8'))
        rows.append(Light(prior_rows[i].uid if i < len(prior_rows) else f'light:{i}',
                          palette[choice].uid if 0 <= choice < len(palette) else f'#index:{choice}',
                          tuple(value(obj, 'position').to_array()), (angles.yaw, angles.pitch, angles.roll),
                          tuple(value(light, 'target point').to_array()),
                          **{key: value(light, field) for key, field in PROPERTIES.items()},
                          flags=enabled(light, 'flags'), lightmap_flags=enabled(light, 'lightmap flags'),
                          name=slot, label=label, folder=value(obj, 'editor folder'),
                          power_group=value(device, 'power group'), position_group=value(device, 'position group'),
                          device_flags=enabled(device, 'flags')))
    return Catalog(stamp.hexdigest(), palette, tuple(rows))


def read(path, root):
    from .backend import read_only_tags
    from .scenario import ScenarioDocument
    with read_only_tags(), ScenarioDocument(path, tags_root=root, game='reach', must_exist=True) as document:
        return catalog(document)


def validate(edit, actual, root=None):
    if edit.before != actual:
        raise ValueError('Scenario lights changed outside Blender. Reload Halo Set Dressing.')
    before, after = edit.before, edit.after
    if len(after.palette) > MAX_PALETTE or len(after.rows) > MAX_PLACEMENTS:
        raise ValueError('Reach supports 256 light tags and 500 light volumes per scenario.')
    layout = [entry.uid for entry in (*after.rows, *after.palette)]
    if len(layout) != len(set(layout)) or any(not uid or uid.startswith('#index:') for uid in layout):
        raise ValueError('Use the light volume controls to create distinct placements.')
    old_palette = {p.uid:p for p in before.palette}
    palette = {p.uid:p.path for p in after.palette}
    for p in after.palette:
        if p.path and p != old_palette.get(p.uid):
            path = tag_path(p.path)
            if root is not None and not (root/path).is_file():
                raise ValueError(f'Missing light tag: {path}')
    old_rows = {r.uid:r for r in before.rows}
    names.validate_labels(before, after)
    for row in after.rows:
        prior = old_rows.get(row.uid)
        if row.palette not in palette:
            if row == prior and row.palette.startswith('#index:') and not 0 <= index(row, {}) < len(palette):
                continue
            raise ValueError('Assign a light tag before placing this volume or removing its palette entry.')
        if row == prior:
            continue
        if palette[row.palette]:
            path = tag_path(palette[row.palette])
            if root is not None and not (root/path).is_file():
                raise ValueError(f'Missing light tag: {path}')
        for point in (row.position, row.rotation, row.target):
            vector(point)
        if row.shape not in SHAPES or row.lightmap not in LIGHTMAP_MODES:
            raise ValueError('Choose a supported light shape and lightmap mode.')
        if set(row.flags)-set(LIGHT_FLAGS) or set(row.lightmap_flags)-set(LIGHTMAP_FLAGS) or set(row.device_flags)-set(DEVICE_FLAGS):
            raise ValueError('Unknown light or device flag.')
        if any(f32(v) < 0. for v in (row.width, row.height, row.falloff, row.cutoff, row.half_life, row.lightmap_scale)):
            raise ValueError('Distances, size and lightmap values must be nonnegative.')
        if not 0. <= f32(row.fov) <= pi+1e-6:
            raise ValueError('Field of view must be between 0 and 180 degrees.')
        if any(not isinstance(i, int) or not -1 <= i <= 32767 for i in (row.folder, row.power_group, row.position_group)):
            raise ValueError('Invalid editor folder or device group.')


def write_flags(row, name, flags, options):
    field = row.field(name)
    for flag in options:
        field.set_flag(flag, flag in flags)


DEVICE_LINKS = ('power_group', 'position_group')


def validate_references(edit, counts, *, device_slots=None):
    folders,devices = counts
    previous = {r.uid:r for r in edit.before.rows}
    for row in edit.after.rows:
        prior = previous.get(row.uid)
        for name,limit in (('folder',folders),('power_group',devices),('position_group',devices)):
            index = getattr(row,name)
            if index < 0 or prior is not None and index == getattr(prior,name):
                continue
            missing = index >= limit
            if name in DEVICE_LINKS and device_slots is not None:
                missing = index >= len(device_slots) or device_slots[index] < 0
            if missing:
                raise ValueError('Choose an existing editor folder or device group for the light.')


def write_row(row, light, palette, *, new):
    row.field('type').set(index(light, palette))
    obj, device, data = (row.field(k).as_struct() for k in ('object data', 'device data', 'light data'))
    if new:
        obj.field('scale').set(0.)
    obj.field('editor folder').set(light.folder)
    set_position(obj, 'position', light.position)
    field = obj.field('rotation')
    field.set(type(field.value)(*light.rotation))
    device.field('power group').set(light.power_group)
    device.field('position group').set(light.position_group)
    write_flags(device, 'flags', light.device_flags, DEVICE_FLAGS)
    write_flags(data, 'flags', light.flags, LIGHT_FLAGS)
    write_flags(data, 'lightmap flags', light.lightmap_flags, LIGHTMAP_FLAGS)
    set_position(data, 'target point', light.target)
    for key, name in PROPERTIES.items():
        data.field(name).set(getattr(light, key))


def stage(document, edit, *, device_slots=None):
    if edit is None:
        return None
    root = document.tag.root()
    before, after = catalog(document, edit.before), edit.after
    validate(edit, before, document.tags_root)
    validate_references(edit, (len(block(root,'editor folders')),len(block(root,'device groups'))), device_slots=device_slots)
    if values(before) == values(after):
        return Saved(before, 0)
    name_table = names.read_names(root)
    slots = {row.uid:row.name for row in before.rows if 0 <= row.name < len(name_table)}
    target_names,_,assigned,retired,renames = names.plan(before,after,name_table,slots)
    names.guard_disk(document, retired)
    if renames:
        from . import scenario_script_point_sources as sources
        sources.stage_renames(document,renames,reference_type='object_name',positions={})
    names.write(document,name_table,target_names)
    old_rows = {r.uid:r for r in before.rows}
    palette = indices(after)
    if before.palette != after.palette:
        entries = block(root, PALETTE)
        prior = {p.uid:(p, entries.snapshot(i)) for i,p in enumerate(before.palette)}
        entries.clear()
        for p in after.palette:
            old = prior.get(p.uid)
            row = entries[entries.paste(len(entries), old[1]) if old else entries.add()]
            if p.path and (not old or p.path != old[0].path):
                name = str(PureWindowsPath(tag_path(p.path)).with_suffix(''))
                row.field('name').set((document.api.parse_group_tag('ligh'), name))
    rows = block(root, PLACEMENTS)
    templates = {r.uid:rows.snapshot(i) for i,r in enumerate(before.rows)}
    rows.clear()
    for r in after.rows:
        new = r.uid not in templates
        row = rows[rows.add() if new else rows.paste(len(rows), templates[r.uid])]
        if new or old_rows[r.uid] != r:
            write_row(row, r, palette, new=new)
        else:
            row.field('type').set(index(r, palette))
        row.field('name').set(assigned[r.uid])
    count = sum(old_rows.get(r.uid) != r for r in after.rows) + len(old_rows.keys()-{r.uid for r in after.rows})
    return Saved(catalog(document, after), count+int(before.palette != after.palette))
