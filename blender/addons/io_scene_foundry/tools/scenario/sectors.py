"""Closed poly curves preserve Reach sector point elevations without mesh topology."""
import bpy
from math import atan2
from mathutils import Matrix, Vector

from ...coordinate_system import axis_rotation
from ...tags.scenario_sectors import TriggerSector, validate, counterclockwise


def new(scene, collection, path, sector, baseline, coordinates, restriction=''):
    curve = bpy.data.curves.new(sector.name or 'Trigger Sector', 'CURVE')
    curve.dimensions = '3D'
    spline = curve.splines.new('POLY')
    spline.points.add(len(sector.points) - 1)
    spline.use_cyclic_u = True
    # Some shipped sectors retain a tilted editor basis. Their points and
    # collision caps are still world-space. Preserve that basis as metadata.
    heading = atan2(sector.forward[1], sector.forward[0])
    rotation = axis_rotation(coordinates.from_halo_rotation) @ Matrix.Rotation(heading, 4, 'Z')
    matrix = Matrix.Translation(coordinates.position(sector.position, world_units=True)) @ rotation
    inverse = matrix.inverted_safe()
    for point, position in zip(spline.points, sector.points):
        point.co = (*tuple(inverse @ coordinates.position(position, world_units=True)), 1)
    ob = bpy.data.objects.new(curve.name, curve)
    collection.objects.link(ob)
    ob.matrix_world = matrix
    ob.display_type = 'WIRE'
    ob.hide_render = True
    ob.nwo.export_this = False
    props = ob.nwo_trigger_box
    props.kind = 'SECTOR'
    props.source, props.tag_name = str(path), sector.name
    props.index, props.baseline, props.restriction = sector.index, baseline, restriction
    props.sector_height = coordinates.distance(sector.height, world_units=True)
    props.sector_sink = coordinates.distance(sector.z_sink, world_units=True)
    props.sector_forward, props.sector_up, props.sector_heading = sector.forward, sector.up, heading
    ob.lock_rotation = (True, True, False)
    if restriction:
        ob.lock_location = ob.lock_rotation = ob.lock_scale = (True,) * 3
    return ob


def outline_geometry(ob, *, evaluated=None, matrix=None):
    if ob.type != 'CURVE' or len(ob.data.splines) != 1:
        raise ValueError(f'{ob.name}: a sector must contain one closed poly spline.')
    if ob.modifiers or ob.data.shape_keys is not None:
        raise ValueError(f'{ob.name}: sector outlines cannot use modifiers or shape keys.')
    curve = ob.data
    if curve.extrude or curve.bevel_depth or curve.offset or curve.bevel_object or curve.taper_object:
        raise ValueError(f'{ob.name}: use Height Above Points and Depth Below Points to size the volume.')
    target = evaluated or ob
    spline = target.data.splines[0]
    if spline.type != 'POLY' or not spline.use_cyclic_u:
        raise ValueError(f'{ob.name}: use a closed Poly spline with straight edges.')
    if matrix is None:
        matrix = target.matrix_world
    axes = matrix.to_3x3()
    basis = axes.normalized()
    if (axes.determinant() <= 0 or min(column.length for column in axes.col) < 1e-8
            or any(abs(basis.col[i].dot(basis.col[j])) > 1e-4 for i, j in ((0, 1), (0, 2), (1, 2)))
            or (basis.col[2] - Vector((0, 0, 1))).length > 1e-4):
        raise ValueError(f'{ob.name}: sectors need positive scale, vertical walls and no shear. Rotate around Z only.')
    return tuple(matrix @ p.co.to_3d() for p in spline.points), axes.col[2].length, basis


def geometry(ob, *, evaluated=None, matrix=None):
    points, scale, basis = outline_geometry(ob, evaluated=evaluated, matrix=matrix)
    props = ob.nwo_trigger_box
    return points, props.sector_height * scale, props.sector_sink * scale, basis


def sample(ob, coordinates, graph=None, *, matrix=None, anchor=None):
    evaluated = ob.evaluated_get(graph) if graph is not None else None
    matrix = (evaluated or ob).matrix_world if matrix is None else matrix
    points, height, sink, basis = geometry(ob, evaluated=evaluated, matrix=matrix)
    to_halo = axis_rotation(coordinates.to_halo_rotation).to_3x3()
    factor = coordinates.to_world_scale
    rotation = to_halo @ basis
    props = ob.nwo_trigger_box
    delta = Matrix.Rotation(atan2(rotation.col[0].y, rotation.col[0].x) - props.sector_heading, 3, 'Z')
    sector = TriggerSector(props.index, props.tag_name, tuple((to_halo @ matrix.translation) * factor),
                           tuple(delta @ Vector(props.sector_forward)), tuple(delta @ Vector(props.sector_up)),
                           tuple(tuple((to_halo @ p) * factor) for p in points), height * factor, sink * factor, anchor)
    validate(sector)
    return counterclockwise(sector)


def wire_vertices(points, height, sink):
    if len(points) < 3:
        return ()
    lo, hi = min(p.z for p in points) - sink, max(p.z for p in points) + height
    bottom = [Vector((p.x, p.y, lo)) for p in points]
    top = [Vector((p.x, p.y, hi)) for p in points]
    lines = []
    for ring in (bottom, top):
        for a, b in zip(ring, ring[1:] + ring[:1]):
            lines.extend((a, b))
    for a, b in zip(bottom, top):
        lines.extend((a, b))
    return lines
