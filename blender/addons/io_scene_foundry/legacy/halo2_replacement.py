"""Represent legacy replacement channels in an editable JMR/JMRX reference.

Tool uses the leading frame to distinguish a constant active channel from an
inactive one. Native replacement playback alone does not retain that distinction.
Recover the reference before runtime correction and keep animated authoring
channels intact. Ordinary Blender keys then retain that distinction, including
deliberate subsequent edits to the reference frame.
"""
import math
import struct
import json


def read_channels(tag, index, count):
    root = tag.root()
    row = (root.field('resources') or root.field('definitions')).as_struct().field('animations').as_block()[index]
    payload = row.field('animation data')
    if payload is None:
        groups = root.field('tag resource groups').as_block()
        group = int(row.field('resource_group').value)
        if not 0 <= group < len(groups):
            raise ValueError('Replacement resource group is out of range')
        members = groups[group].field('tag_resource').as_resource().as_struct().field('group_members').as_block()
        member = int(row.field('resource_group_member').value)
        if not 0 <= member < len(members):
            raise ValueError('Replacement resource member is out of range')
        row = members[member]
        payload = row.field('animation_data')
    encoded_count = int(row.field('node count').value) & 0xff
    if not 0 < encoded_count <= count:
        raise ValueError('Halo 2 replacement node count does not match its skeleton')
    sizes = [int(f.value) for f in row.field('data sizes').as_struct().fields()
             if f.type_name not in {'pad', 'terminator'}]
    if len(sizes) != 7 or any(size < 0 for size in sizes):
        raise ValueError('Halo 2 replacement has invalid animation section sizes')
    blob = bytes(payload.value)
    width = ((encoded_count + 31) // 32) * 4
    if sizes[0] not in {0, width * 3} or sizes[1] not in {0, width * 3}:
        raise ValueError('Halo 2 replacement has invalid channel flag sizes')
    # Static codec, compressed codec, static flags, animated flags, then the
    # movement/auxiliary and retained uncompressed data. No codec decoding here.
    offset = sizes[4] + sizes[6] + sizes[0]
    if sum(sizes) != len(blob) or offset + sizes[1] > len(blob):
        raise ValueError('Halo 2 replacement channel flags exceed the payload')
    flags = [[False, False, False] for _ in range(count)]
    if sizes[1]:
        for node in range(encoded_count):
            for component in range(3):  # rotation, translation, scale
                word = struct.unpack_from('<I', blob, offset + component * width + node // 32 * 4)[0]
                flags[node][component] = bool(word & (1 << (node % 32)))
    return flags


class ReplacementReferenceConflict(ValueError):
    """Stored corrections cannot define one editable reference pose."""


def authoring_pose(pose, flags, parents, corrections):
    """Rebuild the editable reference before runtime JMRX parent correction.

    Despite the block's name, JMRX derives each orientation from the named
    boundary node's object-space leading frame, including non-root boundaries.
    These orientations supply the discarded reference, not playback keys.
    Inactive channels use that reference while animated channels stay decoded.
    """
    if not corrections:
        return pose
    import numpy as np
    from ..tags.animation_authoring import hierarchy_order, local_transform, qnormalize, qrotate, qmultiply
    reference = np.array(pose['leading_frame'], dtype=float)
    frames = np.array(pose['frames'], dtype=float)
    count = len(parents)
    if reference.shape != (count, 8) or frames.ndim != 3 or frames.shape[1:] != (count, 8):
        raise ValueError('Replacement reference does not match its playback')
    if len(flags) != count or any(len(mask) != 3 for mask in flags):
        raise ValueError('Replacement channel masks are malformed')
    targets = {}
    for node, transform in corrections:
        if not 0 <= node < count:
            raise ValueError('Replacement correction node is out of range')
        target = node
        value = np.array(transform, dtype=float)
        if value.shape != (8,) or not np.isfinite(value).all() or value[7] <= 0:
            raise ValueError('Replacement correction has an invalid reference transform')
        value[3:7] = qnormalize(value[3:7])
        if (previous := targets.get(target)) is not None:
            if np.allclose(previous[[0, 1, 2, 7]], value[[0, 1, 2, 7]], atol=1e-7, rtol=0) and (
                    _same_rotation(previous[3:7], value[3:7])):
                continue
            raise ReplacementReferenceConflict('Replacement corrections disagree about their boundary reference')
        targets[target] = value
    world = np.empty_like(reference)
    for node in hierarchy_order(parents):
        parent = parents[node]
        if node in targets:
            world[node] = targets[node]
            reference[node] = world[node] if parent == -1 else local_transform(world[node], world[parent])
        elif parent == -1:
            world[node] = reference[node]
        else:
            p, local = world[parent], reference[node]
            world[node, :3] = p[:3] + qrotate(p[3:7], local[:3] * p[7])
            world[node, 3:7] = qnormalize(qmultiply(p[3:7], local[3:7]))
            world[node, 7] = p[7] * local[7]
    for node, mask in enumerate(flags):
        for component, (lo, hi) in enumerate(((3, 7), (0, 3), (7, 8))):
            if not mask[component]:
                frames[:, node, lo:hi] = reference[node, lo:hi]
    return dict(pose, leading_frame=reference.tolist(), frames=frames.tolist())


def _same_rotation(a, b):
    lengths = math.sqrt(sum(x*x for x in a) * sum(x*x for x in b))
    if not math.isfinite(lengths) or lengths < 1e-12:
        raise ValueError('Halo 2 replacement has an invalid reference rotation')
    # Independently compressed fallback/reference poses differ by a few
    # thousandths of a degree even for the same intended constant rotation.
    return abs(sum(x*y for x, y in zip(a, b))) / lengths >= 1 - 1.25e-7


def reference_pose(pose, flags):
    """Separate collapsed active channels from the discarded leading sample.

    Work in local Halo units before import transforms. This also keeps inactive
    child channels constant when an active parent's reference changes. No source
    pose is reapplied at export, so authors can edit playback or explicitly make
    a channel inactive by matching its reference to its constant playback.
    """
    frames = pose['frames']
    reference = pose.get('leading_frame') or ()
    count = len(flags)
    if not frames or len(reference) != count or any(len(frame) != count for frame in frames):
        raise ValueError('Halo 2 replacement reference does not match its playback')
    if any(len(mask) != 3 for mask in flags):
        raise ValueError('Halo 2 replacement channel masks are malformed')
    leading = [list(node) for node in reference]
    changes = []
    for node, mask in enumerate(flags):
        samples = [reference[node], *(frame[node] for frame in frames)]
        if any(len(sample) != 8 or not all(math.isfinite(v) for v in sample) for sample in samples):
            raise ValueError('Halo 2 replacement contains an invalid transform')
        first = samples[0]
        if mask[0] and all(_same_rotation(first[3:7], sample[3:7]) for sample in samples[1:]):
            # A modest reference-only turn survives Tool's static-channel test.
            x, y, z, w = first[3:7]
            sine, cosine = math.sin(.1), math.cos(.1)
            leading[node][3:7] = (x*cosine+y*sine, y*cosine-x*sine,
                                   z*cosine+w*sine, w*cosine-z*sine)
            changes.append((node, 'rotation'))
        if mask[1] and all(math.dist(first[:3], sample[:3]) <= 1e-6 for sample in samples[1:]):
            leading[node][0] += .1
            changes.append((node, 'translation'))
        if mask[2] and all(abs(first[7] - sample[7]) <= 1e-5 for sample in samples[1:]):
            leading[node][7] += .1
            changes.append((node, 'scale'))
    return dict(pose, leading_frame=[tuple(node) for node in leading]), changes


def export_tracks(tracks, metadata, frame_count, to_halo_scale):
    """Remove sampling roundoff from still-constant, originally inactive tracks.

    A new authored change exceeds this numerical tolerance and takes the normal
    compiler path. Active channels and their editable reference are untouched.
    """
    if not metadata:
        return tracks
    data = json.loads(metadata)
    if data.get('game') not in {'halo2', 'halo3', 'halo3odst'} or data.get('animation_type') != 'replacement':
        return tracks
    names, flags = data['node_names'], data['animated_node_flags']
    if len(names) != len(flags) or len(set(names)) != len(names) or any(len(mask) != 3 for mask in flags):
        raise ValueError('Halo 2 replacement channel metadata is malformed')
    result = dict(tracks)
    for name, mask in zip(names, flags):
        if name not in tracks:
            continue  # Renamed/new bones use their currently authored tracks.
        positions, rotations, scales = tracks[name]
        positions, rotations, scales = list(positions), list(rotations), list(scales)
        if not mask[0]:
            first = rotations[:4]
            length = math.sqrt(sum(x*x for x in first))
            first = [x/length for x in first]
            def close(q):
                norm = math.sqrt(sum(x*x for x in q))
                return min(max(abs(x-y/norm) for x,y in zip(first,q)),
                           max(abs(x+y/norm) for x,y in zip(first,q))) <= 5e-7
            if all(close(rotations[i*4:i*4+4]) for i in range(frame_count)):
                rotations = first * frame_count
        if not mask[1] and all(math.dist(positions[:3], positions[i*3:i*3+3]) * abs(to_halo_scale) <= 1e-6
                               for i in range(frame_count)):
            positions = positions[:3] * frame_count
        if not mask[2] and all(max(abs(x-y) for x,y in zip(scales[:9],scales[i*9:i*9+9])) <= 1e-6
                               for i in range(frame_count)):
            scales = scales[:9] * frame_count
        result[name] = positions, rotations, scales
    return result


def world_frames(tracks, names, parents, frame_count):
    """Compose JMR's uniform-scale transforms without a second float32 roundtrip.

    Float32 world matrices can make a constant child look animated after Tool
    derives its local transform again. Keep the sampled local pose and compose
    its object-space input in double precision. Nonuniform authoring keeps the
    existing matrix/decomposition path (JMR itself stores only a scalar scale).
    """
    for positions, rotations, scales in tracks.values():
        if (len(positions) != frame_count*3 or len(rotations) != frame_count*4
                or len(scales) != frame_count*9):
            raise ValueError('Halo 2 replacement track length does not match its frames')
        for frame in range(frame_count):
            scale = scales[frame*9:frame*9+9]
            if (max(abs(scale[i]-scale[0]) for i in (4,8)) > 1e-5
                    or any(abs(scale[i]) > 1e-5 for i in (1,2,3,5,6,7))):
                return None

    def multiply(a, b):
        x,y,z,w = a; X,Y,Z,W = b
        return (w*X+x*W+y*Z-z*Y, w*Y-x*Z+y*W+z*X,
                w*Z+x*Y-y*X+z*W, w*W-x*X-y*Y-z*Z)

    def normalized(q):
        length = math.sqrt(sum(x*x for x in q))
        if not math.isfinite(length) or length < 1e-12:
            raise ValueError('Halo 2 replacement has an invalid sampled rotation')
        return tuple(x/length for x in q)

    frames = []
    for frame in range(frame_count):
        world, visiting = {}, set()
        def build(name):
            if name in world:
                return world[name]
            if name in visiting:
                raise ValueError('Halo 2 replacement skeleton contains a cycle')
            visiting.add(name)
            positions, rotations, scales = tracks[name]
            p = tuple(positions[frame*3:frame*3+3])
            q = normalized(rotations[frame*4:frame*4+4])
            scale = scales[frame*9]
            parent = parents[name]
            if parent != -1:
                pp,pq,ps = build(names[parent])
                offset = multiply(multiply(pq, (*[x*ps for x in p],0.)),
                                  (-pq[0],-pq[1],-pq[2],pq[3]))[:3]
                p = tuple(x+y for x,y in zip(pp,offset))
                q = normalized(multiply(pq,q))
                scale *= ps
            visiting.remove(name)
            world[name] = p,q,scale
            return world[name]
        for name in names:
            build(name)
        frames.append(world)
    return frames
