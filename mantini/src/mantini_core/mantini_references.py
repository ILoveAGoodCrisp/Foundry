"""Read-only reference frames, marker catalogs and world-to-local picking."""
from dataclasses import dataclass
from pathlib import Path
import struct
import time

from mantini_core import mantini_pose as pose; from mantini_core import mantini_spatial_native as native
from foundry_runtime.reach_model import quote
from mantini_core.mantini_spatial import xyz


def handle(session, client, deadline, point):
    def query(expression):
        remaining = deadline-time.monotonic()
        if remaining <= 0: raise TimeoutError('Reference lookup timed out')
        return client.request(expression, remaining)
    if point.space in {'ACTOR', 'VEHICLE'}:
        from mantini_core.remote_mantini import _reference_member
        rig = getattr(getattr(session, '_mantini_state', None), 'rig', None)
        if rig is None: raise ValueError('Create the referenced preview squad first')
        count = query(f'(mantini_get_runtime_squad_cell_count {quote(rig.name)})')
        if count.type_id != 8 or count.value < 1: raise ValueError('Preview belongs to an earlier map; create it again')
        member = _reference_member(rig, point)
        result = member.actor_handle if point.space == 'ACTOR' else member.vehicle_handle
    else:
        expression = '(player_get 0)' if point.space == 'PLAYER' else f'(list_get {quote(point.object_name)} 0)'
        result = query(expression).raw_value
    if result is None or result == 0xffffffff: raise ValueError('The reference object is absent; spawn it before picking')
    return result


def frame(session, client, deadline, point):
    reference = handle(session, client, deadline, point)
    if point.marker or point.follow:
        matrix, _ = native.object_frame(session, client, deadline, reference, point.marker)
        return pose.matrix_pose(matrix)
    try: return native.object_pose(session, client, deadline, reference)
    except ValueError as exc:
        if 'unseated, unattached' not in str(exc): raise
        matrix, _ = native.object_frame(session, client, deadline, reference)
        return pose.matrix_pose(matrix)


@dataclass(frozen=True)
class Pick:
    world: tuple
    local: tuple


def pick(session, point, *, world=None, ray=None, distance=1000, expected=None, timeout=5):
    """Capture the parent frame at confirmation, on the same serialized worker."""
    point.validate()
    if point.space == 'WORLD': raise ValueError('Choose a relative reference')
    if ray is None: world = xyz(world)
    elif not 0 < distance <= 10000: raise ValueError('Invalid ray distance')
    generation = session.info().connections
    def operation(client, deadline):
        before = native.map_snapshot(session)
        if expected is not None and before != expected: raise ValueError('The game map changed; reopen the picker')
        position = world
        if ray is not None:
            origin, direction = xyz(ray[0]), pose.unit(xyz(ray[1]))
            position = native._request(session, client, deadline, 1, origin,
                tuple(v*distance for v in direction), expected=before)
            if position is None: return None
        local = xyz(pose.local_position(position, frame(session, client, deadline, point)))
        if session.info().connections != generation or native.map_snapshot(session) != before:
            raise ValueError('Game connection or map changed during relative picking')
        return Pick(position, local)
    return session._submit_operation(operation, timeout)


def model_name(session, datum):
    """Salt-checked tag-name table, matching the existing loaded-map reader."""
    from mantini_core.mantini_live import MAP_PROFILES
    process = session.process
    profile = MAP_PROFILES[process.image.build.sha256]
    def read(address, size):
        if not 0x10000 <= address <= 0x00007fffffffffff-size: raise ValueError('Model name is not ready')
        return process.read(address, size)
    array = struct.unpack('<Q', read(process.base+profile.names, 8))[0]
    header = read(array, 0x58)
    stride = struct.unpack_from('<Q', header, 0x20)[0]
    count = struct.unpack_from('<i', header, 0x44)[0]
    data = struct.unpack_from('<Q', header, 0x50)[0]
    index = datum & 0xffff
    if not header[0x31] or not 0 <= index < count <= 65536 or not 16 <= stride <= 4096: raise ValueError('Model name table is not ready')
    address = data + stride*index
    row = read(address,16)
    if profile.salted and struct.unpack_from('<H',row)[0] != datum >> 16: raise ValueError('Model definition changed')
    pointer = struct.unpack_from('<Q',row,8)[0]
    raw = bytearray()
    while len(raw) < 256:
        cursor = pointer+len(raw)
        chunk = read(cursor,min(32,256-len(raw),4096-(cursor&4095)))
        raw.extend(chunk.split(b'\0',1)[0])
        if b'\0' in chunk: break
    else: raise ValueError('Model path is too long')
    if struct.unpack('<Q', read(process.base+profile.names,8))[0] != array or read(array,0x58) != header or read(address,16) != row:
        raise ValueError('Model name changed during refresh')
    from mantini_core.remote_mantini import tag_path
    name = raw.decode('ascii').replace('\\','/')
    if not name.lower().endswith('.model'): name += '.model'
    return tag_path(Path(session.project_path)/'tags', name, 'model')


def markers(tags_root, source, *, game='reach'):
    """Read model marker groups without saving any source tags."""
    from foundry_runtime.tags.backend import TagDocument, read_only_tags
    from foundry_runtime.tags.ai import AIUnitDocument
    from foundry_runtime.tags.object import ObjectDocument
    from foundry_runtime.tags.model import ModelDocument
    kwargs = dict(tags_root=tags_root, game=game, must_exist=True)
    with read_only_tags():
        if str(source).lower().endswith('.character'):
            with AIUnitDocument(source, **kwargs) as doc: source = doc.resolve_import().unit
        if not str(getattr(source, 'RelativePathWithExtension', source)).lower().endswith('.model'):
            with ObjectDocument(source, **kwargs) as doc: source = doc.reference_model.Path
        if source is None: raise ValueError('This reference has no model')
        with ModelDocument(source, **kwargs) as doc: render = doc.reference_render_model.Path
        if render is None: return ()
        with TagDocument(render, **kwargs) as doc:
            return tuple(sorted({str(doc.value(row,'name')) for row in doc.block(doc.tag.root(),'marker groups') if doc.value(row,'name')}))


def live_markers(session, point):
    point.validate()
    generation = session.info().connections
    def operation(client, deadline):
        before = native.map_snapshot(session)
        datum = native.object_model(session,client,deadline,handle(session,client,deadline,point))
        names = () if datum == 0xffffffff else markers(Path(session.project_path)/'tags', model_name(session,datum))
        if session.info().connections != generation or native.map_snapshot(session) != before:
            raise ValueError('Reference map changed during marker refresh')
        return names, before
    return session._submit_operation(operation, 10)
