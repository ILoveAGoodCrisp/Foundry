"""Populate instance broad phases in an editable, staged structure BSP."""
from collections import defaultdict
from math import dist

from . import prefab_mopp as mopp
from .prefab_geometry import classify_instances, cluster_collision_bounds, reach_bounds
from .prefab_transfer import block, definitions, instances, render, value


def _append_ids(rows, field, indices):
    for index in indices:
        slot = rows.add()
        rows[slot].field(field).set(index)


def _halo2(tag, by_cluster):
    # In editable H2 tags these two streams are empty. The engine builds
    # them from the per-cluster instance lists and definition collision.
    physics = tag.root().field('structure_physics').as_struct()
    if physics.field('mopp code').as_data():
        raise ValueError("Cannot add prefabs to a Halo 2 BSP with baked structure physics")
    for ci, indices in by_cluster.items():
        cluster = block(tag.root(), 'clusters')[ci]
        if cluster.field('collision mopp code').as_data():
            raise ValueError("Cannot add prefabs to a Halo 2 cluster with baked collision")
        _append_ids(block(cluster, 'instanced geometry indices'), 'instanced geometry index', indices)


def _buckets(tag, ci):
    mesh = value(block(tag.root(), 'clusters')[ci], 'mesh index')
    meshes = render(tag.root(), 'meshes')
    if not 0 <= mesh < len(meshes):
        raise ValueError(f"Cluster {ci} has no render mesh for prefab instances")
    return block(meshes[mesh], 'instance buckets')


def _add_buckets(tag, ci, indices):
    placements = instances(tag.root())
    definitions_by_id = definitions(tag.root())
    grouped = defaultdict(list)
    for i in indices:
        di = value(placements[i], 'instance definition')
        grouped[(di, value(definitions_by_id[di], 'mesh index'))].append(i)

    lookup = {(value(bucket, 'definition index'), value(bucket, 'mesh index')): i
              for i, bucket in enumerate(_buckets(tag, ci))}
    # Structural changes invalidate other blam_tags views, including parents.
    for key, members in grouped.items():
        buckets = _buckets(tag, ci)
        if key in lookup:
            row = buckets[lookup[key]]
        else:
            if len(buckets) >= 2048:
                raise ValueError(f"Cluster {ci} exceeds its instance bucket limit")
            row = buckets[buckets.add()]
            row.field('definition index').set(key[0])
            row.field('mesh index').set(key[1])
        _append_ids(block(row, 'instances'), 'instance index', members)


def _halo3_collision(tag, ci, added):
    indices = [value(item, 'instance index') for bucket in _buckets(tag, ci)
               for item in block(bucket, 'instances')]
    boxes = cluster_collision_bounds(tag.root(), indices)
    if not boxes.keys() & set(added):
        return
    cluster = block(tag.root(), 'clusters')[ci]
    collision = cluster.field('collision instanced geometry').as_struct()
    trees = block(collision, 'mopp code block')
    if not len(trees):
        collision.field('cluster shape').as_struct().field('cluster index').set(ci)
        base = collision.field('mopp bv tree shape').as_struct().field('base').as_struct()
        base.field('size').set(0)
        base.field('count').set(128)
        base.field('type').set(27)
        trees.add()
    elif len(trees) != 1:
        raise ValueError(f"Cluster {ci} has multiple collision MOPPs")
    mopp.write(trees[0], boxes)


_GROUPS = 'instance group to instance spheres'
_GROUP_TREES = 'instance group to instance mopps'
_CLUSTERS = 'cluster to instance group spheres'
_CLUSTER_TREES = 'cluster to instance group mopps'


def _reach_group(tag, members, cluster_count, decorator):
    groups = block(tag.root(), _GROUPS)
    if len(groups) >= 4096:
        raise ValueError("Too many Reach instance visibility groups")
    gi = groups.add()
    row = groups[gi]
    placements = instances(tag.root())
    boxes = {i: reach_bounds(placements[i]) for i in members}
    low, high = mopp.enclosing_box(boxes.values())
    center = tuple((a + b) / 2 for a, b in zip(low, high))
    offsets = {i: dist(center, value(placements[i], 'world bounding sphere center').to_array())
               for i in members}
    radius = max(offsets[i] + value(placements[i], 'world bounding sphere radius') for i in members)
    distance = max(value(placements[i], 'imposter transition complete distance') for i in members)
    field = row.field('center')
    field.set(type(field.value)(*center))
    row.field('radius').set(max(radius, dist(center, high)) + .002)
    row.field('cluster count').set(cluster_count)
    row.field('flags').set_flag('is decorator type', decorator)
    row.field('maximum imposter distance').set(distance)
    row.field('minimum centrifugal distance from group center').set(max(offsets.values()))
    _append_ids(block(row, 'instance indices'), 'index', members)
    trees = block(tag.root(), _GROUP_TREES)
    trees.add()
    mopp.write(trees[gi], boxes)
    return gi


def _reach_cluster(tag, ci, additions):
    row = block(tag.root(), _CLUSTERS)[ci]
    row.field('flags').set_flag('optimized mopp', True)
    ids = block(row, 'instance group indices')
    _append_ids(ids, 'index', additions)
    # Optimized keys index this cluster's list, NOT the BSP-wide group table.
    placements = instances(tag.root())
    groups = block(tag.root(), _GROUPS)
    boxes = {}
    for local, item in enumerate(ids):
        members = block(groups[value(item, 'index')], 'instance indices')
        boxes[local] = mopp.enclosing_box(reach_bounds(placements[value(m, 'index')]) for m in members)

    field = block(tag.root(), 'clusters')[ci].field('instance imposter cluster mopp index')
    index = field.value
    trees = block(tag.root(), _CLUSTER_TREES)
    if index == -1:
        index = len(trees)
        field.set(index)
        trees.add()
    elif not 0 <= index < len(trees):
        raise ValueError(f"Invalid Reach cluster MOPP index {index}")
    mopp.write(trees[index], boxes)


def _reach_visibility(tag, memberships):
    root = tag.root()
    kd = root.field('instance kd hierarchy').as_struct()
    if any(len(block(kd, name)) for name in ('hash data', 'nodes', 'in use masks', 'cluster table')):
        raise ValueError("Cannot update a baked Reach instance KD hierarchy")
    count = len(block(root, 'clusters'))
    groups = len(block(root, _GROUPS))
    if groups != len(block(root, _GROUP_TREES)):
        raise ValueError("Inconsistent Reach instance group tables")
    if not groups and len(instances(root)) > len(memberships):
        raise ValueError("Missing native Reach visibility groups")
    root.field('flags').set_flag('has instance groups', True)
    clusters = block(root, _CLUSTERS)
    if not len(clusters):
        for _ in range(count):
            clusters.add()
    if len(clusters) != count:
        raise ValueError("Inconsistent Reach cluster visibility tables")

    placements = instances(tag.root())
    batches = defaultdict(list)
    for i, cluster_ids in memberships.items():
        row = placements[i]
        decorator = ('collidable' not in value(row, 'flags') and
                     value(row, 'world bounding sphere radius') < .4)
        batches[(cluster_ids, decorator)].append(i)
    affected = defaultdict(list)
    for (cluster_ids, decorator), batch in batches.items():
        # Up to 24 per group keeps the native direct placement key format.
        for start in range(0, len(batch), 24):
            gi = _reach_group(tag, batch[start:start+24], len(cluster_ids), decorator)
            for ci in cluster_ids:
                affected[ci].append(gi)
    for ci, additions in affected.items():
        _reach_cluster(tag, ci, additions)


def update_spatial(tag, game, first_instance):
    """Finish a batch appended to a clean BSP. Discard the staging tag on error."""
    count = len(instances(tag.root()))
    if not 0 <= first_instance <= count:
        raise ValueError("Invalid start of prefab instance range")
    if first_instance == count:
        return {}
    memberships, physics = classify_instances(tag, game, first_instance)
    by_cluster = defaultdict(list)
    for index, clusters in memberships.items():
        for ci in clusters:
            by_cluster[ci].append(index)
    if game == 'halo2':
        _halo2(tag, by_cluster)
    else:
        mopp.extend_structure(tag, physics)
        for ci, indices in by_cluster.items():
            _add_buckets(tag, ci, indices)
            if game != 'reach':
                _halo3_collision(tag, ci, indices)
        if game == 'reach':
            _reach_visibility(tag, memberships)
    return memberships
