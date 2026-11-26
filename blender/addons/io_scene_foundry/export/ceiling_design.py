"""Write a private Reach Tool sidecar for a ceiling-only structure design."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
import struct
import xml.etree.ElementTree as ET

from ..granny_export import model as g, write_geometry_file
from ..granny_export.adapter import metadata
from ..tags import structure_ceiling_edit as tags
from .export_info import ExportInfo, MeshType, ObjectType


NAME = 'ceilings'


def command(relative):
    return ['import', str(relative / f'{NAME}.sidecar.xml'), 'force', 'local']


@contextmanager
def owned_directory(root, relative):
    root = Path(root).resolve()
    path = root / relative
    if path.resolve() != path or not path.is_relative_to(root) or path == root:
        raise ValueError('The temporary ceiling build directory must stay within its project root.')
    path.mkdir()
    try:
        yield path
    finally:
        if path.resolve() == path and path.is_relative_to(root) and path.is_dir():
            shutil.rmtree(path)


def floats(values):
    data = tuple(c for point in values for c in point)
    return g.Buffer(g.Scalar.REAL32, 3, len(data)//3, struct.pack(f'<{len(data)}f', *data))


def geometry(surfaces):
    material = g.Material('invalid', metadata({'bungie_shader_path': r'shaders\invalid', 'bungie_shader_type': 'shader'}))
    meshes, bones = [], [g.Bone('Scene', -1)]
    for index, surface in enumerate(surfaces):
        name = f'ceiling_{index}'
        fields = metadata({'bungie_object_type': ObjectType.mesh.value, 'bungie_mesh_type': MeshType.boundary_surface.value,
                           'bungie_mesh_boundary_surface_type': surface.kind,
                           'bungie_mesh_boundary_surface_name': surface.name})
        positions = floats(tuple(v * 100 for v in point) for tri in surface.triangles for point in tri)
        normals = floats(n for tri in surface.triangles for n in (tags.normal(tri),) * 3)
        vertices = g.VertexData((g.Attribute('Position', 'Position', positions), g.Attribute('Normal', 'Normal', normals)))
        count = positions.count
        indices = g.Buffer(g.Scalar.INT32, 1, count, struct.pack(f'<{count}i', *range(count)))
        topology = g.Topology(indices, (g.MaterialGroup(0, 0, count // 3),))
        meshes.append(g.Mesh(name, vertices, topology, (material,), (name,), fields))
        bones.append(g.Bone(name, 0, metadata=fields))
    skeleton = g.Skeleton('Scene', tuple(bones))
    export_info = g.Skeleton('BungieExportInfo',
        (g.Bone('BungieExportInfo', -1, metadata=metadata(ExportInfo([], []).create_info())),))
    units = 1 / .03048
    axes = g.CoordinateConversion(units, (0., -1., 0.), (0., 0., 1.), (-1., 0., 0.))
    return g.ExportFile('ceilings.blend', g.ArtToolInfo('Blender', 5, 3, 64, units), g.ExporterInfo('Foundry', (1, 0, 0)),
                        axes, materials=(material,), skeletons=(export_info, skeleton), meshes=tuple(meshes),
                        vertex_data=tuple(m.vertices for m in meshes), topologies=tuple(m.topology for m in meshes),
                        models=(g.Model('Scene', skeleton, tuple(meshes)), g.Model('BungieExportInfo', export_info)))


def write_sidecar(folder, relative):
    tree = ET.Element('Metadata')
    header = ET.SubElement(tree, 'Header')
    for key, value in (('MainRev', '0'), ('PointRev', '6'), ('Description', 'Foundry ceiling collision build'),
                       ('DirectoryType', 'TAE.Shared.NWOAssetDirectory'), ('Schema', '1'), ('AnimationOnly', 'False')):
        ET.SubElement(header, key).text = value
    asset = ET.SubElement(tree, 'Asset', Name=NAME, Type='scenario')
    outputs = ET.SubElement(asset, 'OutputTagCollection')
    ET.SubElement(outputs, 'OutputTag', Type='scenario').text = str(relative / NAME)
    ET.SubElement(tree, 'FaceCollections')
    content = ET.SubElement(ET.SubElement(tree, 'Contents'), 'Content', Name=NAME, Type='design')
    design = ET.SubElement(content, 'ContentObject', Name='', Type='structure_design')
    network = ET.SubElement(design, 'ContentNetwork', Name=f'{NAME}_design_default', Type='')
    ET.SubElement(network, 'InputFile').text = '.'
    ET.SubElement(network, 'IntermediateFile').text = str(relative / f'{NAME}.gr2')
    ET.SubElement(ET.SubElement(design, 'OutputTagCollection'), 'OutputTag', Type='structure_design').text = str(relative / NAME)
    ET.ElementTree(tree).write(folder / f'{NAME}.sidecar.xml', encoding='UTF-8', xml_declaration=True)


def compile_design(path, baseline, surfaces, relative, data_root, tags_root, run_tool):
    tags.validate_source(surfaces)
    if not surfaces:
        return tags.collect_build(None, tags_root, path, baseline, surfaces)
    with ExitStack() as stack:
        source = stack.enter_context(owned_directory(data_root, relative))
        output = stack.enter_context(owned_directory(tags_root, relative))
        write_geometry_file(geometry(surfaces), source / f'{NAME}.gr2')
        write_sidecar(source, relative)
        run_tool()
        return tags.collect_build(output / 'local' / f'{NAME}.structure_design', tags_root, path, baseline, surfaces)
